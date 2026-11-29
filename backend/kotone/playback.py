"""再生制御 — 再生スコープ、リピート／シャッフル／ランダム、ラウドネス補正。

設計の詳細は ``docs/design-notes.md`` を参照。要点だけ再掲する。

* **スコープ (PlayScope)** … 「アルバム内」「プレイリスト内」「全曲」等の再生範囲。
  再生開始時にスコープの全曲を MPD のキューへ読み込む。
* **シャッフル（重複なし）** … MPD の ``random`` フラグ。キューを走査しきるまで
  重複しないので要件を満たす。
* **ランダム（重複あり）** … MPD に相当機能が無いため独自実装。キューを
  ``[再生中, 次の1曲]`` に保ち、曲が変わるたびに次の 1 曲を抽選して追加する。
  次曲を先にキューへ入れておくことで MPD の gapless 機構がそのまま効く。
* **ラウドネス補正** … 曲が変わるたびに ``setvol`` で実効音量を計算し直す。
  UI に見せるのはユーザーが設定した音量のほうで、補正値は裏に隠す。
* **DSD の音量バイパス** … DSD を USB DAC へそのまま（ネイティブ / DoP）送って
  いる曲のあいだは、音量を 100 に固定してラウドネス補正を止める。MPD の
  ソフトウェア音量は DSD を素通しにするので、スライダーを動かしても音は
  変わらない（:mod:`kotone.outputs` の冒頭を参照）。
"""

from __future__ import annotations

import asyncio
import logging
import random
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Literal

from kotone.db import Database
from kotone.events import EventBus
from kotone.library.tags import DSD_EXTENSIONS
from kotone.mpdclient import MPDConnection, MPDUnavailable
from kotone.outputs import BLUETOOTH_OUTPUT_NAME, read_alsa_hw_params
from kotone.repository import LibraryRepository
from kotone.settings import SettingsStore

log = logging.getLogger(__name__)

RepeatMode = Literal["off", "one", "range"]
OrderMode = Literal["normal", "shuffle", "random"]

REPEAT_MODES: tuple[str, ...] = ("off", "one", "range")
ORDER_MODES: tuple[str, ...] = ("normal", "shuffle", "random")

#: ランダムモードで先読みしておく曲数（gapless のために 1 曲だけ先行させる）
RANDOM_LOOKAHEAD = 1

#: 一時停止からの再開時、これ以上ずれていたら止めた位置へ戻す（秒）
RESUME_DRIFT_TOLERANCE = 0.4

#: 曲が変わったときに実効音量を移す時間（秒）。
#:
#: ラウドネス補正はソフトウェアミキサーの音量で当てているため、曲が変わった
#: 瞬間に setvol で切り替えると出力に段差ができ、「プツッ」というノイズになる。
#: 実ライブラリには隣り合う曲で 29dB 差（音量 100 → 41 の跳び）という例もある。
#: 曲間が無音なら気づかないが、ギャップレス再生でつながっているライブ盤などでは
#: 段差がそのまま聴こえる。数百ミリ秒かけて移せば段差が無くなる。
SONG_CHANGE_FADE_SECONDS = 0.35

#: 音量スライダー操作を反映する時間（秒）。追従が遅れない範囲で段差を消す
USER_VOLUME_FADE_SECONDS = 0.12

#: DSD をそのまま送っている曲の終わる何秒前に、次の PCM の曲の音量を入れるか。
#:
#: DSD から PCM へ移ると MPD は出力を開き直し、出力バッファを一気に埋める。
#: 曲が変わってから setvol しても、埋まった分は 100 のまま鳴る（実機で、曲が
#: 変わってから音量が下がるまで 20 ms 前後の 100 を観測した）。DSD には音量が
#: 効かないので、DSD の終わり際に下げておけば DSD の音は変わらない。バッファ
#: （USB DAC で 1 秒未満）より十分長くとる。
DSD_HANDOVER_SECONDS = 2.0

#: フェード中に setvol を送る間隔（秒）。
#:
#: 細かいほど段差が小さくなる。1 段ごとに mixer イベントが返ってくるが、
#: フェード中の配信は止めてあるので 50 回/秒でも負荷にはならない。
#: 音量は 0〜100 の整数なので、これ以上細かくしても同じ値を送るだけになる。
VOLUME_FADE_STEP_SECONDS = 0.02


@dataclass
class PlayScope:
    kind: str = "all"           # all | album | artist | genre | year | playlist
    id: str | None = None
    label: str = "すべての曲"

    def as_dict(self) -> dict[str, Any]:
        return {"kind": self.kind, "id": self.id, "label": self.label}


@dataclass
class _RandomState:
    """ランダム（重複あり）モードの内部状態。"""

    pool: list[str] = field(default_factory=list)   # スコープ内の全曲パス
    recent: list[str] = field(default_factory=list)  # 直近に選んだ曲（連続回避用）


class PlaybackController:
    def __init__(
        self,
        mpd: MPDConnection,
        db: Database,
        repo: LibraryRepository,
        settings: SettingsStore,
        events: EventBus,
        outputs: Any = None,
        bluetooth: Any = None,
    ) -> None:
        self.mpd = mpd
        self.db = db
        self.repo = repo
        self.settings = settings
        self.events = events
        #: 出力先（USB DAC / Bluetooth）と BT の情報。再生中画面に出すために持つ
        self.outputs = outputs
        self.bluetooth = bluetooth

        self.scope = PlayScope()
        self.repeat_mode: RepeatMode = "off"
        self.order_mode: OrderMode = "normal"
        self.user_volume = 60

        self._random = _RandomState()
        self._expected_volume: int | None = None
        #: 実行中の音量フェード。新しいフェードが始まったら前のものは打ち切る
        self._fade_task: asyncio.Task[None] | None = None
        #: 最後に MPD へ送った音量（フェードを途中から引き継ぐときの起点）
        self._last_sent_volume: int | None = None
        #: いまの音量が DSD の音量バイパス（100 固定）によるものか
        self._bypassing = False
        #: DSD の出力方式の反映を 1 本ずつにする。起動時は start() と接続の
        #: イベントから同時に呼ばれ、両方が出力を入れ替えようとしていた
        self._dsd_lock = asyncio.Lock()
        #: DSD の終わり際に次の PCM の曲の音量を入れる見張り（DSD_HANDOVER_SECONDS）
        self._handover_task: asyncio.Task[None] | None = None
        #: 次の曲で DAC へ送る形式が変わるので、今の曲の終わりで止まるよう
        #: 構えた曲の組（今の曲の ID, 次の曲の ID）。_sync_format_change_stop を参照
        self._format_stop: tuple[str, str] | None = None
        #: 曲頭のウォームアップの無音の最中か（曲が変わった知らせで音量を戻さない）
        self._warming_up = False
        self._last_song_id: str | None = None
        # 一時停止した位置と、そのときの曲（再開時のズレ補正に使う）
        self._paused_at: float | None = None
        self._paused_song_id: str | None = None
        # 直前の再生状態と、明示的な停止かどうか（範囲を鳴らし終えた判定に使う）
        self._last_play_state: str | None = None
        self._user_stopped = False
        self._returning_to_top = False
        self._lock = asyncio.Lock()
        self._cached_state: dict[str, Any] = {}

    # ============================================================ 起動・復元

    async def start(self) -> None:
        self._restore_state()
        self.mpd.on_event(self._on_mpd_event)
        # MPD が落ちていてもバックエンドの起動は止めない。接続できたら
        # idle イベント経由で設定が反映される。
        if await self.mpd.wait_connected(timeout=2.0):
            try:
                await self._apply_mode_flags()
                await self._disable_crossfade()
                await self.apply_dsd_output()
            except MPDUnavailable:
                log.warning("起動時に MPD へ設定を反映できませんでした")

    def _restore_state(self) -> None:
        row = self.db.query_one("SELECT * FROM player_state WHERE id = 1")
        if not row:
            return
        self.scope = PlayScope(
            kind=row["scope_kind"],
            id=row["scope_id"],
            label=self.repo.scope_label(row["scope_kind"], row["scope_id"]),
        )
        if row["repeat_mode"] in REPEAT_MODES:
            self.repeat_mode = row["repeat_mode"]
        if row["order_mode"] in ORDER_MODES:
            self.order_mode = row["order_mode"]
        self.user_volume = int(row["user_volume"])

    def _persist_state(self) -> None:
        self.db.execute(
            """
            UPDATE player_state SET scope_kind = ?, scope_id = ?, repeat_mode = ?,
                order_mode = ?, user_volume = ?, updated_at = datetime('now')
            WHERE id = 1
            """,
            (self.scope.kind, self.scope.id, self.repeat_mode,
             self.order_mode, self.user_volume),
        )
        self.db.commit()

    # ============================================================ イベント

    async def _on_mpd_event(self, subsystems: set[str]) -> None:
        try:
            if "connection" in subsystems and self.mpd.connected:
                # 再接続時にモードを入れ直す。MPD が再起動していても DSD の出力方式
                # （dop 属性と USB DAC の 2 出力のどちらか）が設定どおりになるように
                await self._apply_mode_flags()
                await self._disable_crossfade()
                await self.apply_dsd_output()
            if "mixer" in subsystems:
                await self._reconcile_external_volume()
            if "player" in subsystems:
                await self._on_song_changed()
            if subsystems & {"player", "playlist", "options"}:
                # 曲・キュー・再生順が変わると「次の曲」も変わりうる
                await self._sync_format_change_stop()

            # フェード中の mixer イベントは自分の setvol が生んだもの。UI に出る
            # 音量（user_volume）は動いていないので、1 段ごとに状態を配信しても
            # 無駄に status を引いて WebSocket を流すだけになる。
            notify = subsystems & {"player", "options", "playlist", "connection"}
            if "mixer" in subsystems and not self._fading:
                notify = True
            if notify:
                await self.broadcast_state()
        except MPDUnavailable:
            self.events.publish("player", {"connected": False})
        except Exception:
            log.exception("MPD イベントの処理でエラーが発生しました")

    async def _on_song_changed(self) -> None:
        status = await self.mpd.status()
        # 曲の終わりで止めた（_sync_format_change_stop）のか、一時停止中に
        # 曲を移したのかを見分けるため、更新される前の状態を控える
        was_playing = self._last_play_state == "play"
        if await self._return_to_scope_top(status):
            return

        song_id = status.get("songid")
        if song_id == self._last_song_id:
            # DSD の終わり際に次の曲の音量を入れた（_hand_over_from_dsd）あとで
            # 前へシークしたら、DSD のあいだは 100 に戻して見張り直す
            if not self._bypassing and await self._dsd_bypass(
                (await self.mpd.current_song()).get("file")
            ):
                await self._apply_loudness(status)
            return
        previous_id = self._last_song_id
        self._last_song_id = song_id

        if was_playing and self._stopped_for_format_change(status, previous_id):
            # 前の曲の終わりで止めてある。ウォームアップしてから鳴らす
            position = _int_or_none(status.get("song"))
            if position is not None:
                log.info("出力の形式が変わるので、ウォームアップしてから次の曲を鳴らします")
                await self._start_with_warmup(position)
                if self.order_mode == "random":
                    await self._top_up_random_queue(await self.mpd.status())
                return

        if self._warming_up:
            # ウォームアップの無音の最中に、そのウォームアップが鳴らし始めた曲の
            # 知らせが届いた。ここで音量を戻すと、曲頭へ戻す前の先行再生が
            # 聴こえてしまう（実機で 0 → 100 のフェードが曲頭へ戻る前に終わって
            # いた）。音量はウォームアップの最後に入れる
            if self.order_mode == "random":
                await self._top_up_random_queue(status)
            return

        await self._apply_loudness(status, fade=SONG_CHANGE_FADE_SECONDS)
        if self.order_mode == "random":
            await self._top_up_random_queue(status)

    async def _return_to_scope_top(self, status: dict[str, Any]) -> bool:
        """範囲を鳴らし終えたら、その先頭で操作待ちにする（NW-ZX300 に倣う）。

        MPD はキューを使い切ると停止するだけなので、画面から曲もアルバムも
        消えてしまう。聴き終えたアルバムをもう一度鳴らすにも、ライブラリから
        探し直すことになる。先頭の曲を一時停止の状態で構えておけば、再生
        ボタンひとつで頭から聴き直せる。

        戻したときは True を返す（続きの処理は次のイベントに任せる）。
        """
        state = status.get("state")
        was_playing = self._last_play_state == "play"
        self._last_play_state = state

        if state != "stop":
            # 停止ボタンの印が次の停止まで残らないよう、鳴り始めたら降ろす
            self._user_stopped = False
            return False
        if not was_playing or self._returning_to_top:
            return False
        if self._user_stopped:
            self._user_stopped = False   # 停止ボタンによる停止はそのまま
            return False
        # リピート中は巻き戻るので鳴らし終わらない。ランダムは曲が足され続ける
        if self.repeat_mode != "off" or self.order_mode != "normal":
            return False
        if (_int_or_none(status.get("playlistlength")) or 0) == 0:
            return False

        self._returning_to_top = True
        try:
            # 先頭を「一時停止・0 秒」に構える。play したままだと鳴ってしまう
            # ので、いったん無音にしてから止める（ごく短くても音は出る）。
            self._cancel_fade()
            # 期待値も合わせて記録する。合わせないと、自分で下げた 0 を
            # 他クライアントによる変更と誤認して user_volume が 0 になる
            self._expected_volume = 0
            await self._send_volume(0)
            await self.mpd.play(0)
            await self.mpd.pause(True)
            await self.mpd.seek(0)
            self._paused_at = None
            self._paused_song_id = None
            self._last_song_id = (await self.mpd.status()).get("songid")
            # 止まっている間に、先頭の曲に合った音量へ戻しておく
            await self._apply_loudness(await self.mpd.status())
        except MPDUnavailable:
            log.warning("範囲の先頭へ戻せませんでした")
        finally:
            self._returning_to_top = False
        log.info("範囲を鳴らし終えたので先頭で待機します: %s", self.scope.label)
        return True

    # ======================================================== 再生スコープ

    async def play_scope(
        self,
        kind: str,
        scope_id: str | None = None,
        *,
        start_track_id: int | None = None,
    ) -> dict[str, Any]:
        """スコープを読み込んで再生を開始する。

        ``start_track_id`` を渡すとその曲から始まる（要件 3.4 / 3.6）。
        """
        async with self._lock:
            tracks = await asyncio.to_thread(self.repo.resolve_scope, kind, scope_id)
            if not tracks:
                raise ValueError("再生できる曲がありません")

            self.scope = PlayScope(
                kind=kind,
                id=str(scope_id) if scope_id is not None else None,
                label=await asyncio.to_thread(self.repo.scope_label, kind, scope_id),
            )
            self._random = _RandomState(pool=[t["path"] for t in tracks])

            await self.mpd.clear()
            if self.order_mode == "random":
                start_path = None
                if start_track_id is not None:
                    start_path = next(
                        (t["path"] for t in tracks if t["id"] == start_track_id), None
                    )
                await self._fill_random_queue(first=start_path)
                await self._start_with_warmup(0)
            else:
                await self.mpd.add_many(t["path"] for t in tracks)
                index = 0
                if start_track_id is not None:
                    index = next(
                        (i for i, t in enumerate(tracks) if t["id"] == start_track_id), 0
                    )
                await self._apply_mode_flags()
                await self._start_with_warmup(index)

            self._persist_state()

        await self._on_song_changed()
        await self.broadcast_state()
        return self.state_snapshot()

    async def resync_scope(self, kind: str, scope_id: str | int) -> bool:
        """再生中の範囲の中身が変わったら、MPD のキューを合わせ直す。

        プレイリストを聴いている最中に曲を足したり消したり並べ替えたりしても、
        MPD のキューは読み込んだときのまま。画面に出ている一覧と実際に鳴る
        順番が食い違い、次の曲が消したはずの曲になる。

        いま鳴っている曲がまだ範囲に残っていれば、その曲は触らずに周りだけ
        入れ替える（曲を消しただけで音が途切れないように）。鳴っている曲
        自体が消された場合は作り直すしかないので、その位置から続ける。

        入れ替えたときだけ True を返す。
        """
        if self.scope.kind != kind or str(self.scope.id) != str(scope_id):
            return False   # 別の範囲を聴いているなら触らない

        async with self._lock:
            tracks = await asyncio.to_thread(self.repo.resolve_scope, kind, scope_id)
            paths = [t["path"] for t in tracks]
            # ランダム（重複あり）はキューに 2 曲しか持たない。抽選の元だけ替える
            self._random.pool = paths
            if self.order_mode == "random":
                return True

            queue = await self.mpd.queue()
            if [item.get("file") for item in queue] == paths:
                return False   # 中身が同じなら触らない（並び替え以外の変更など）

            status = await self.mpd.status()
            song = await self.mpd.current_song()
            current_path = song.get("file")
            current_id = status.get("songid")
            was_playing = status.get("state") == "play"

            if not paths:
                await self.mpd.clear()
                return True

            if current_path in paths and current_id is not None:
                await self._rebuild_around_current(queue, paths, current_path, current_id)
            else:
                # 鳴っている曲が範囲から消えた。作り直して、その位置から続ける
                position = _int_or_none(status.get("song")) or 0
                await self.mpd.clear()
                await self.mpd.add_many(paths)
                await self.mpd.play(min(position, len(paths) - 1))
                if not was_playing:
                    await self.mpd.pause(True)
            return True

    async def _rebuild_around_current(
        self, queue: list[dict[str, Any]], paths: list[str], current_path: str, current_id: str
    ) -> None:
        """再生中の曲だけ残して、その周りを新しい並びに入れ替える。

        MPD は再生中でない曲をキューから消しても鳴っている音に影響しない。
        消して足すだけなので、曲の変わり目を待たずに反映できる。
        """
        for item in queue:
            song_id = item.get("id")
            if song_id is not None and str(song_id) != str(current_id):
                await self.mpd.delete_id(int(song_id))

        # 残った 1 曲を挟むように、前から順に入れていく
        keep = paths.index(current_path)
        for index, path in enumerate(paths):
            if index == keep:
                continue
            await self.mpd.add_id(path, position=index)

    async def play_tracks(self, track_ids: list[int], *, start_index: int = 0) -> None:
        """任意の曲リストを直接キューへ入れて再生する（検索結果からの再生など）。"""
        async with self._lock:
            tracks = [self.repo.get_track(tid) for tid in track_ids]
            paths = [t["path"] for t in tracks if t]
            if not paths:
                raise ValueError("再生できる曲がありません")
            self.scope = PlayScope(kind="custom", id=None, label="選択した曲")
            self._random = _RandomState(pool=paths)
            await self.mpd.clear()
            await self.mpd.add_many(paths)
            await self._apply_mode_flags()
            await self._start_with_warmup(min(start_index, len(paths) - 1))
            self._persist_state()
        await self.broadcast_state()

    # ============================================================ 基本操作

    async def toggle(self) -> None:
        status = await self.mpd.status()
        state = status.get("state")
        if state == "play":
            await self.pause()
            return
        await self._prepare_output()
        if state == "pause":
            await self._resume()
        else:
            await self.mpd.play()

    async def play(self) -> None:
        await self._prepare_output()
        status = await self.mpd.status()
        if status.get("state") == "pause":
            await self._resume()
        else:
            await self.mpd.play()

    async def pause(self) -> None:
        # 再開時に同じ位置へ戻せるよう、止めた位置を控えておく
        status = await self.mpd.status()
        self._paused_at = _float_or_none(status.get("elapsed"))
        self._paused_song_id = status.get("songid")
        await self.mpd.pause(True)

    async def _resume(self) -> None:
        """一時停止から再開する。止めた位置とのズレを補正する。

        MPD は出力バッファに溜めた分を破棄して再開するため、止めた位置より
        数秒先から鳴り始めることがある（実測で 1〜3 秒）。バッファ量に依存する
        挙動なので、止めた位置を控えておいて再開後に戻す。
        """
        await self.mpd.pause(False)
        if self._paused_at is None:
            return
        status = await self.mpd.status()
        if _did_not_start(status):
            # 出力を開けず、一時停止へ戻った。ここでシークすると MPD はエラーを
            # 消してしまい、画面に理由が届かない（実機で確認）。止めた位置は
            # 次にうまく再開できたときに合わせる
            return
        if status.get("songid") != self._paused_song_id:
            self._paused_at = None
            return
        elapsed = _float_or_none(status.get("elapsed"))
        if elapsed is not None and abs(elapsed - self._paused_at) > RESUME_DRIFT_TOLERANCE:
            await self.mpd.seek(self._paused_at)
        self._paused_at = None

    async def stop(self) -> None:
        # 自分で止めたのか、キューを使い切って止まったのかを見分ける印
        self._user_stopped = True
        await self.mpd.stop()

    async def next(self) -> None:
        """次の曲へ進む。終端では何もしない。

        リピートもシャッフルも設定していない状態で最後の曲から進めると、MPD は
        キューを使い切って再生を止める。画面は「再生していません」になり、
        聴いていたアルバムへ戻る手がかりまで消えてしまう。アートワークの
        スワイプは指が滑っただけでも発生するので、終端では受け付けない。
        """
        status = await self.mpd.status()
        if await self.at_queue_end(status):
            return
        # 次に鳴る曲は MPD が決めている（シャッフルでも nextsong で分かる）。
        # 曲送りは出力バッファを捨てるので、送る前に音量を合わせておく
        target = _int_or_none(status.get("nextsong"))
        await self._preset_loudness(target)
        if (target is not None and status.get("state") == "play"
                and await self._format_changes_to(target)):
            # 形式の違う曲へ移ると DAC が同期し直すので、曲頭をウォームアップで守る。
            # play(nextsong) は next と同じ曲へ移る（ランダムでもキューの次の 1 曲）
            await self._start_with_warmup(target)
            return
        # ランダム（重複あり）ではキューに次の 1 曲が入っているので、通常の
        # next で進める。進んだ後のイベントで補充される。
        await self.mpd.next()

    async def at_queue_end(self, status: dict[str, Any] | None = None) -> bool:
        """次に進む先が無い状態か（曲送りを受け付けない条件）。

        リピート中なら巻き戻るので終端ではなく、ランダム（重複あり）なら
        次の曲が足されるので尽きない。シャッフルは MPD の random に任せて
        いるため、ここでは終端と見なさない。

        ``status`` を渡せば MPD への問い合わせを省ける（状態の配信は頻繁に
        起きるので、そのたびに status を引き直さない）。
        """
        if self.repeat_mode != "off" or self.order_mode != "normal":
            return False
        if status is None:
            status = await self.mpd.status()
        if status.get("state") == "stop":
            return False    # 止まっているなら再生開始を邪魔しない
        position = _int_or_none(status.get("song"))
        length = _int_or_none(status.get("playlistlength"))
        if position is None or length is None:
            return False
        return position >= length - 1

    async def previous(self) -> None:
        status = await self.mpd.status()
        elapsed = float(status.get("elapsed") or 0)
        # 3 秒以上再生していたら曲の先頭へ戻す（一般的なプレイヤーの挙動）
        if elapsed > 3.0:
            await self.mpd.seek(0)
            return
        if self.order_mode == "random":
            # ランダムでは過去のキューを保持していないため先頭へ戻すだけにする
            await self.mpd.seek(0)
            return
        if self.order_mode != "shuffle":
            # シャッフルでは MPD がどの曲へ戻すか分からないので先回りしない。
            # 曲戻しも出力バッファを捨てるので、送る前に音量を合わせておく
            position = _int_or_none(status.get("song"))
            if position is not None:
                target = position - 1
                if target < 0:
                    # 先頭からの曲戻しが末尾へ回るのは範囲リピート中だけ
                    length = _int_or_none(status.get("playlistlength")) or 0
                    target = length - 1 if self.repeat_mode == "range" else -1
                await self._preset_loudness(target)
                if (target >= 0 and status.get("state") == "play"
                        and await self._format_changes_to(target)):
                    # 曲送りと同じく、形式の違う曲へ戻るときは曲頭を守る
                    await self._start_with_warmup(target)
                    return
        await self.mpd.previous()

    async def seek(self, seconds: float) -> None:
        # 手動シーク後は、一時停止位置の記録が古くなるので捨てる
        self._paused_at = None
        await self.mpd.seek(max(0.0, seconds))

    # ============================================================ モード

    async def set_repeat(self, mode: RepeatMode) -> None:
        if mode not in REPEAT_MODES:
            raise ValueError(f"未知のリピートモードです: {mode}")
        self.repeat_mode = mode
        await self._apply_mode_flags()
        self._persist_state()
        await self.broadcast_state()

    async def set_order(self, mode: OrderMode) -> None:
        if mode not in ORDER_MODES:
            raise ValueError(f"未知の再生順モードです: {mode}")
        previous = self.order_mode
        self.order_mode = mode
        await self._apply_mode_flags()

        if mode == "random" and previous != "random":
            await self._enter_random_mode()
        elif previous == "random" and mode != "random":
            await self._leave_random_mode()

        self._persist_state()
        await self.broadcast_state()

    async def _apply_mode_flags(self) -> None:
        await self.mpd.set_repeat(self.repeat_mode in ("one", "range"))
        await self.mpd.set_single(self.repeat_mode == "one")
        await self.mpd.set_random(self.order_mode == "shuffle")
        await self.mpd.set_consume(False)

    async def _disable_crossfade(self) -> None:
        """MPD 側のクロスフェードを必ず切る。

        KOTONE はクロスフェードを提供しない（:mod:`kotone.settings` の
        冒頭に理由を書いてある）。MPD は state_file に crossfade を残すので、
        以前の設定や他のクライアントの操作が生き残らないようにする。
        """
        await self.mpd.set_crossfade(0)

    # ------------------------------------------------ ランダム（重複あり）

    async def _enter_random_mode(self) -> None:
        """現在の曲を残したままキューをランダムモードの形へ組み替える。"""
        if not self._random.pool:
            tracks = await asyncio.to_thread(
                self.repo.resolve_scope, self.scope.kind, self.scope.id
            )
            self._random.pool = [t["path"] for t in tracks]
        if not self._random.pool:
            return

        status = await self.mpd.status()
        current = await self.mpd.current_song()
        current_path = current.get("file")
        was_playing = status.get("state") == "play"

        await self.mpd.clear()
        await self._fill_random_queue(first=current_path)
        if was_playing:
            await self.mpd.play(0)
            if current_path:
                # 途中まで聴いていた位置を復元する
                elapsed = float(status.get("elapsed") or 0)
                if elapsed > 1.0:
                    await self.mpd.seek(elapsed)

    async def _leave_random_mode(self) -> None:
        """スコープの全曲をキューへ戻す（通常／シャッフルへの復帰）。

        キューを作り直すため再生が止まる。再生位置を控えておき、
        同じ曲の同じ位置から続けられるようにする（モードを一巡させても
        曲の先頭に巻き戻らないようにするため）。
        """
        tracks = await asyncio.to_thread(
            self.repo.resolve_scope, self.scope.kind, self.scope.id
        )
        if not tracks:
            return

        status = await self.mpd.status()
        current = await self.mpd.current_song()
        current_path = current.get("file")
        elapsed = float(status.get("elapsed") or 0)
        was_playing = status.get("state") == "play"

        await self.mpd.clear()
        await self.mpd.add_many(t["path"] for t in tracks)
        if not current_path:
            return

        index = next((i for i, t in enumerate(tracks) if t["path"] == current_path), None)
        if index is None:
            return

        await self.mpd.play(index)
        if elapsed > 1.0:
            await self.mpd.seek(elapsed)
        if not was_playing:
            await self.mpd.pause(True)

    async def _fill_random_queue(self, *, first: str | None = None) -> None:
        if first:
            await self.mpd.add_id(first)
            self._remember(first)
        while True:
            queue = await self.mpd.queue()
            if len(queue) >= 1 + RANDOM_LOOKAHEAD:
                break
            pick = self._pick_random()
            if pick is None:
                break
            await self.mpd.add_id(pick)
            self._remember(pick)

    async def _top_up_random_queue(self, status: dict[str, Any]) -> None:
        """曲が切り替わったら、消費済みを削って次の 1 曲を補充する。"""
        try:
            position = int(status.get("song", 0))
        except (TypeError, ValueError):
            position = 0

        queue = await self.mpd.queue()
        # 再生位置より前のエントリを削除して、常に先頭が再生中になるようにする
        for entry in queue[:position]:
            try:
                await self.mpd.delete_id(int(entry["id"]))
            except Exception:  # pragma: no cover - 競合時は次回に任せる
                pass

        queue = await self.mpd.queue()
        while len(queue) < 1 + RANDOM_LOOKAHEAD:
            pick = self._pick_random()
            if pick is None:
                break
            await self.mpd.add_id(pick)
            self._remember(pick)
            queue = await self.mpd.queue()

    def _pick_random(self) -> str | None:
        pool = self._random.pool
        if not pool:
            return None
        avoid = int(self.settings.get("random_avoid_last") or 0)
        recent = set(self._random.recent[-avoid:]) if avoid else set()
        candidates = [p for p in pool if p not in recent] or pool
        return random.choice(candidates)  # noqa: S311 - 暗号用途ではない

    def _remember(self, path: str) -> None:
        self._random.recent.append(path)
        limit = max(1, int(self.settings.get("random_avoid_last") or 0)) * 4
        if len(self._random.recent) > limit:
            del self._random.recent[:-limit]

    # ==================================================== 再生開始の欠落対策

    async def _start_with_warmup(self, position: int) -> None:
        """曲頭が欠けないように再生を開始する（要件 3.1）。

        MPD が停止状態から再生を始めると ALSA デバイスを開き直すため、
        USB DAC がサンプリングレートを補足し終えるまでの数百 ms は音が出ない。
        プリギャップの短い曲では、この間に曲の先頭が失われてしまう。

        そこで「無音のまま先行再生してデバイスと DAC を起こし、
        ロックが済んでから曲頭へ戻す」ことで、先頭を必ず鳴らす。
        再生中で、同じ形式の曲へ移るだけならデバイスは開いたままなので行わない。
        形式（サンプリングレート・チャンネル数）の違う曲へ移るときは、
        MPD がデバイスを開き直し、DAC も同期し直すので、停止からと同じく行う
        （USB DAC 直結でも DDC 経由でも、レートが変われば同期し直しは避けられない）。

        Bluetooth では行わない。A2DP にサンプリングレートを追従させる必要は
        無く、逆に曲頭へ戻すシークがストリームの取り直し（bluealsa の
        "PCM drop"）を招いて、鳴り始めの数秒が途切れる。実機のログで、
        再生開始の 1〜2 秒後に必ず PCM drop が出ていることを確認した。

        DSD をそのまま送る曲でも行わない。setvol 0 が DSD に効かないので、
        無音にならずに曲頭の数百 ms が 2 回鳴ってしまう。
        """
        await self._prepare_output()
        # 出力バッファは play の直後に一気に埋まる。埋まる前に音量を入れる
        await self._preset_loudness(position)

        warmup_ms = self._warmup_ms()
        if (warmup_ms <= 0 or await self._bluetooth_output()
                or await self._dsd_bypass(await self._path_at(position))):
            await self.mpd.play(position)
            return

        status = await self.mpd.status()
        if status.get("state") == "play" and not await self._format_changes_to(position):
            # デバイスは開いたまま使える。曲間は MPD の gapless に任せる
            await self.mpd.play(position)
            return

        try:
            # ウォームアップ中は無音にする。直前の音量操作のフェードが残っていると、
            # この 0 の上から音量を戻し続け、終わった値を外部からの変更と誤認して
            # スライダーの値が変わる（実機で再現）。先にフェードを止め、期待値も
            # 送る前に記録する（_return_to_scope_top と同じ）
            self._cancel_fade()
            self._expected_volume = 0
            self._warming_up = True
            await self._send_volume(0)
            await self.mpd.play(position)
            await asyncio.sleep(warmup_ms / 1000)
            # デバイスが開いた状態で曲頭へ戻す。開けなかったときは戻さない
            # （シークすると MPD がエラーを消し、画面に理由が届かなくなる）
            if not _did_not_start(await self.mpd.status()):
                await self.mpd.seek(0)
        finally:
            # 音量は「元の値」ではなく、いま鳴っている曲に対する実効音量を
            # 計算し直して設定する。ウォームアップの間に曲が変わっている
            # （play で別の曲へ移った）ので、元の値は前の曲のもの。
            # 曲が変わった知らせでは音量を戻さないので（_on_song_changed）、
            # ここで入れる。
            self._warming_up = False
            await self._apply_loudness(await self.mpd.status())

    def _warmup_ms(self) -> int:
        return int(self.settings.get("startup_warmup_ms") or 0)

    async def _format_changes_to(self, position: int) -> bool:
        """キューの ``position`` の曲へ移ると、DAC へ送る形式が変わるか。"""
        try:
            current = await self.mpd.current_song()
            target = await self.mpd.song_at(position)
        except MPDUnavailable:
            return False
        return _format_differs(current, target)

    async def _sync_format_change_stop(self) -> None:
        """次の曲で形式が変わるなら、今の曲の終わりで止まるよう MPD に構えさせる。

        曲の自然な変わり目で形式が変わると、MPD は出力を開き直して次の曲を
        そのまま鳴らす。DAC が同期し直すあいだ（E50 II で数百 ms）は音が出ず、
        プリギャップの短い曲では先頭が欠ける。変わり目は MPD の中で起きる
        ので、曲が変わったと知ってから無音にしても間に合わない。

        そこで MPD の ``single oneshot`` で今の曲の終わりに止めておく。MPD 0.24.4
        では次の曲の先頭で一時停止になる（実機で確認）。止まったところで
        :meth:`_on_song_changed` がウォームアップしてから鳴らす。

        条件が崩れたら（キューや再生順が変わって次の曲が変わったなど）構えを
        解く。single はリピート（1 曲）の設定どおりに戻す。
        """
        status = await self.mpd.status()
        armed = self._format_stop
        if (armed is not None and self._last_song_id == armed[0]
                and status.get("state") == "pause" and status.get("songid") == armed[1]):
            # 構えたとおりに止まったが、曲が変わったこと（player）をまだ処理して
            # いない。single が 0 に戻った知らせ（options）が先に届いたときに起きる。
            # 構えを残しておき、_on_song_changed に任せる
            return
        target = await self._format_stop_target(status)
        self._format_stop = target
        single = str(status.get("single", "0"))
        if target is not None:
            if single != "oneshot":
                await self.mpd.set_single_oneshot()
        elif single == "oneshot":
            await self.mpd.set_single(self.repeat_mode == "one")

    async def _format_stop_target(
        self, status: dict[str, Any]
    ) -> tuple[str, str] | None:
        """曲の終わりで止めるべきなら（今の曲の ID, 次の曲の ID）を返す。"""
        if status.get("state") not in ("play", "pause"):
            return None
        if self.repeat_mode == "one":
            return None          # 同じ曲を繰り返すので形式は変わらない
        song_id = status.get("songid")
        next_id = status.get("nextsongid")
        if not song_id or not next_id or song_id == next_id:
            return None
        if self._warmup_ms() <= 0 or await self._bluetooth_output():
            return None          # ウォームアップしないなら止めても曲間が延びるだけ
        try:
            current = await self.mpd.current_song()
            upcoming = await self.mpd.song_by_id(next_id)
        except MPDUnavailable:
            return None
        if not _format_differs(current, upcoming):
            return None
        if await self._dsd_bypass((upcoming or {}).get("file")):
            return None          # DSD は無音にできず、ウォームアップしない
        return str(song_id), str(next_id)

    def _stopped_for_format_change(
        self, status: dict[str, Any], previous_id: str | None
    ) -> bool:
        """いまの一時停止が、構えておいた曲の終わりの停止か。"""
        armed = self._format_stop
        if armed is None or status.get("state") != "pause":
            return False
        if armed != (str(previous_id), str(status.get("songid"))):
            return False
        self._format_stop = None
        return True

    # ============================================================ 音量

    @property
    def external_volume(self) -> bool:
        """音量をアンプ側で操作する構成か（UI のスライダーを出さない）。"""
        return self.settings.get("volume_control") == "external"

    def _base_volume(self) -> int:
        """ラウドネス補正をかける前の基準音量。

        外部アンプで音量を取る構成では MPD 側を最大に保ち、補正による
        減衰だけを効かせる（デジタル減衰を最小限にするため）。
        """
        return 100 if self.external_volume else self.user_volume

    async def set_volume(self, volume: int) -> None:
        self.user_volume = max(0, min(100, int(volume)))
        self._persist_state()
        # スライダーを大きく動かしたときの段差を消す。追従が遅れない程度に短く
        await self._apply_loudness(
            await self.mpd.status(), fade=USER_VOLUME_FADE_SECONDS
        )
        await self.broadcast_state()

    async def refresh_volume(self) -> None:
        """音量に関わる設定の変更を、いま鳴っている音量へすぐ反映する。

        音量の操作方法（スライダーの有効・無効）やラウドネス補正を変えても、
        これまでは次の曲へ移るまで MPD の音量が変わらなかった。スライダーで
        下げたまま無効にすると、下げた音量のまま残っていた。
        """
        await self._apply_loudness(await self.mpd.status(), fade=USER_VOLUME_FADE_SECONDS)

    async def apply_dsd_output(self) -> None:
        """設定「DSD の出力方式」を MPD の出力へ反映する。

        USB DAC の 2 つの出力は同じ機器を指すので、鳴っている最中には入れ
        替えられない（新しいほうが開けずに一時停止する。実測）。dop 属性も
        出力を開き直すまで効かない。そこで、入れ替えるときや DSD の曲を
        鳴らしているときは一時停止してから反映し、止めた位置から再開する。
        一時停止中なら MPD は機器を閉じているので、そのまま入れ替えられる。
        """
        if self.outputs is None:
            return
        async with self._dsd_lock:
            mode = self.settings.get("dsd_output") or "pcm"
            # MPD を再起動すると、出力が 1 つも有効でない状態で立ち上がる
            # （OutputController.restore_if_none）。接続のたびにここを通る
            await self.outputs.restore_if_none(mode)
            status = await self.mpd.status()
            reopen = False
            if status.get("state") == "play":
                song = await self.mpd.current_song()
                is_dsd = PurePosixPath(song.get("file") or "").suffix.lower() in DSD_EXTENSIONS
                reopen = is_dsd or await self.outputs.dsd_mode_needs_swap(mode)
            if reopen:
                await self.pause()
            try:
                await self.outputs.apply_dsd_mode(mode)
            finally:
                if reopen:
                    await self.play()
            await self.refresh_volume()

    async def _reconcile_external_volume(self) -> None:
        """他クライアント等が音量を変えた場合に、その値を新しいユーザー基準にする。

        ここでラウドネス係数で割り戻すと、直前に再生していたトラックのゲインに
        依存して user_volume が変動（例: ゲイン +3.95dB のトラック後に外部で 20 に
        すると 20÷1.58≈13 になる）してしまうため、割り戻さずに観測値をそのまま
        採用する。ラウドネス補正は次のトラック切り替え時に改めて適用される。
        """
        if self.external_volume:
            return  # 音量はアンプ側で取る構成なので追随しない
        if self._bypassing:
            return  # DSD をそのまま送っている間は音量が効かない。100 は自分で入れた値
        if self._fading:
            # フェード中は自分の setvol が次々と mixer イベントを生む。観測値が
            # 1 つ前の段の値になることがあり、外部からの変更と見分けられない。
            return
        status = await self.mpd.status()
        try:
            observed = int(status.get("volume", -1))
        except (TypeError, ValueError):
            return
        if observed < 0 or self._expected_volume is None:
            return
        if observed == self._expected_volume:
            return  # 自分の setvol による mixer イベントは無視する
        self.user_volume = max(0, min(100, observed))
        self._expected_volume = observed
        self._persist_state()

    async def _apply_loudness(
        self, status: dict[str, Any], *, fade: float = 0.0
    ) -> None:
        """現在の曲に合わせて実効音量を設定する。

        ``fade`` を指定すると、その秒数をかけて今の音量から移す。曲の変わり目で
        一気に変えると段差がノイズになるため（:data:`SONG_CHANGE_FADE_SECONDS`）。

        DSD の音量バイパスに入るとき・出るときはフェードしない。DSD には音量が
        効かないので段差は生まれず、DSD から PCM へ戻るときにフェードすると、
        PCM の曲の頭が最大音量から下りてくることになる。
        """
        song = await self.mpd.current_song()
        effective, bypass = await self._volume_for(song.get("file"))
        was_bypassing = self._bypassing
        self._bypassing = bypass
        if bypass or was_bypassing:
            fade = 0.0
        self._watch_dsd_end(status.get("songid") if bypass else None)
        try:
            current = int(status.get("volume", -1))
        except (TypeError, ValueError):
            current = -1

        # フェードの途中なら、status の値より「最後に送った値」のほうが実際の
        # 音量に近い（status は 1 つ前の段のことがある）。そこから続けて動かす。
        if self._fading and self._last_sent_volume is not None:
            current = self._last_sent_volume
        self._cancel_fade()

        # 期待値は setvol より先に記録する。set_volume が発する mixer idle
        # イベントが _reconcile_external_volume に「外部変更」と誤認されて
        # 音量がドリフトするのを防ぐ（記録前にイベントが処理されるレース対策）。
        self._expected_volume = effective
        if current == effective:
            return
        if fade <= 0 or current < 0:
            await self._send_volume(effective)
            return
        self._fade_task = asyncio.create_task(self._fade_volume(current, effective, fade))

    async def _preset_loudness(self, position: int | None) -> None:
        """これから鳴らす曲の音量を、MPD が音を作り始める前に入れておく。

        再生開始・曲送り・曲戻しでは、MPD は出力バッファを捨てて新しい曲で
        埋め直す。埋め直しは一瞬で終わるので、鳴り始めてから setvol しても
        間に合わない。既に埋まった分は補正前の音量のまま出ていく。

        Raspberry Pi 4B + bluez-alsa の実測でバッファは約 1.1 秒あり、曲送りの
        直後に「1 秒ほど前の曲の音量で鳴ってから補正値へ滑る」形になる。
        USB DAC もバッファが浅いだけで同じことが起きている。

        曲の自然な変わり目（ギャップレス）ではバッファを捨てないので、この
        先回りは要らない。書き込み位置と再生位置が同じだけずれているため、
        変わり目に送った setvol はそのまま新しい曲の頭に当たる（実測で確認）。
        """
        if position is None or position < 0:
            return
        try:
            song = await self.mpd.song_at(position)
        except MPDUnavailable:
            return
        path = (song or {}).get("file")
        if not path:
            return
        effective, bypass = await self._volume_for(path)
        if bypass:
            # DSD には音量が効かないので、鳴り始めてから 100 にすれば足りる
            # （曲が変わったときの _apply_loudness が入れる）。先に上げると、
            # 捨てられる前の今の曲が一瞬だけ最大音量で鳴る
            return
        if effective == self._expected_volume:
            return
        self._cancel_fade()
        self._expected_volume = effective
        # 今が DSD のバイパス中でも、DSD は音量で変わらないので先に下げてよい
        self._bypassing = False
        await self._send_volume(effective)

    def _watch_dsd_end(self, song_id: str | None) -> None:
        """DSD の曲の終わり際に、次の曲の音量を先に入れる見張りを（張り直す）。

        ``song_id`` が None なら見張りをやめる（DSD の音量バイパスでない）。
        """
        if self._handover_task is not None and not self._handover_task.done():
            if song_id is not None and getattr(self._handover_task, "song_id", None) == song_id:
                return   # 同じ曲を見張っている（スライダー操作などで呼ばれた）
            self._handover_task.cancel()
        self._handover_task = None
        if song_id is None:
            return
        task = asyncio.create_task(self._hand_over_from_dsd(song_id))
        task.song_id = song_id  # type: ignore[attr-defined]
        self._handover_task = task

    async def _hand_over_from_dsd(self, song_id: str) -> None:
        """DSD の曲が残り :data:`DSD_HANDOVER_SECONDS` になったら、次の曲の音量を入れる。

        自然な曲の変わり目で DSD から PCM へ移るときのためのもの。曲送りと
        曲戻しは :meth:`_preset_loudness` が送る前に入れている。シークや
        一時停止で残り時間が変わるので、寝て待たずに 1 秒おきに確かめる。
        次も DSD なら何もしない（:meth:`_preset_loudness` が見送る）。
        """
        try:
            while True:
                status = await self.mpd.status()
                if status.get("songid") != song_id or not self._bypassing:
                    return
                wait = 1.0
                elapsed = _float_or_none(status.get("elapsed"))
                duration = _float_or_none(status.get("duration"))
                if status.get("state") == "play" and elapsed is not None and duration:
                    remaining = duration - elapsed
                    if remaining <= DSD_HANDOVER_SECONDS:
                        await self._preset_loudness(_int_or_none(status.get("nextsong")))
                        return
                    wait = min(remaining - DSD_HANDOVER_SECONDS, 1.0)
                await asyncio.sleep(wait)
        except MPDUnavailable:
            return

    async def _send_volume(self, value: int) -> None:
        self._last_sent_volume = value
        await self.mpd.set_volume(value)

    def _cancel_fade(self) -> None:
        if self._fade_task is not None and not self._fade_task.done():
            self._fade_task.cancel()
        self._fade_task = None

    @property
    def _fading(self) -> bool:
        """音量フェードの実行中か（外部音量への追随を止める判断に使う）。"""
        return self._fade_task is not None and not self._fade_task.done()

    async def _fade_volume(self, start: int, target: int, duration: float) -> None:
        """音量を段階的に動かす。

        setvol はそのたびに mixer イベントを生む。フェード中は観測値が
        1 つ前の段の値であることがあり、外部からの変更と見分けられないため、
        :meth:`_reconcile_external_volume` 側で追随を止めている。
        """
        # 音量は整数なので、差の分より細かく刻んでも同じ値を送るだけになる。
        # 長いフェードでは刻みのほうを広げて、無駄な setvol を出さない。
        distance = abs(target - start)
        steps = max(1, min(round(duration / VOLUME_FADE_STEP_SECONDS), distance))
        interval = duration / steps
        try:
            for step in range(1, steps + 1):
                await self._send_volume(round(start + (target - start) * step / steps))
                if step < steps:
                    await asyncio.sleep(interval)
        except MPDUnavailable:
            log.debug("音量フェード中に MPD との接続が切れました")

    async def _volume_for(self, path: str | None) -> tuple[int, bool]:
        """その曲を鳴らすときに MPD へ入れる音量と、DSD の音量バイパスか。"""
        if await self._dsd_bypass(path):
            return 100, True
        factor = await self._factor_for_path(path) if path else 1.0
        return max(0, min(100, round(self._base_volume() * factor))), False

    async def _dsd_bypass(self, path: str | None) -> bool:
        """その曲を、音量を掛けずに DSD のまま DAC へ送るか。

        設定ではなく、いま有効な出力で決める。USB DAC のビットパーフェクト側
        （ネイティブ / DoP）なら DSD はそのまま出ていく。USB DAC (PCM) と
        Bluetooth では MPD が PCM に変換するので、音量もラウドネス補正も効く。
        「PCM に変換」を選んでいても mpd.conf に USB DAC (PCM) が無ければ、
        ビットパーフェクト側で鳴るのでバイパスになる。

        出力が分からないときはバイパスしない。DSD がそのまま出ていくなら音量は
        どのみち効かず、PCM に変換されるならユーザーの音量が効く。どちらでも
        100 に上げるより大きくはならない。
        """
        if not path or PurePosixPath(path).suffix.lower() not in DSD_EXTENSIONS:
            return False
        if self.outputs is None:
            return False
        try:
            active = await self.outputs.active()
        except Exception:
            log.debug("出力先を取得できませんでした", exc_info=True)
            return False
        if not active:
            return False
        return not (active.get("bluetooth") or active.get("dsd_pcm"))

    async def _path_at(self, position: int | None) -> str | None:
        if position is None or position < 0:
            return None
        try:
            song = await self.mpd.song_at(position)
        except MPDUnavailable:
            return None
        return (song or {}).get("file")

    async def _factor_for_path(self, path: str) -> float:
        """指定した曲に適用すべき音量倍率。補正が無効なら 1.0。"""
        if not self.settings.get("loudness_enabled"):
            return 1.0
        track = await asyncio.to_thread(self.repo.get_track_by_path, path)
        if not track:
            return 1.0

        mode = self.settings.get("loudness_mode") or "track"
        gain = track.get("album_gain_db") if mode == "album" else track.get("track_gain_db")
        peak = track.get("album_peak") if mode == "album" else track.get("track_peak")
        if gain is None:
            return 1.0

        preamp = float(self.settings.get("loudness_preamp_db") or 0.0)
        factor = 10 ** ((float(gain) + preamp) / 20.0)

        if self.settings.get("loudness_clip_prevention") and peak:
            try:
                max_factor = 1.0 / float(peak)
            except (TypeError, ValueError, ZeroDivisionError):
                max_factor = factor
            factor = min(factor, max(max_factor, 0.01))
        return max(0.01, min(factor, 4.0))

    # ============================================================ 状態

    async def build_state(self) -> dict[str, Any]:
        if not self.mpd.connected:
            return {
                "connected": False,
                "scope": self.scope.as_dict(),
                "repeat": self.repeat_mode,
                "order": self.order_mode,
                "volume": self.user_volume,
                "volume_control": self.settings.get("volume_control"),
                "volume_locked": False,
                "state": "stop",
                "can_next": False,
            }
        status = await self.mpd.status()
        song = await self.mpd.current_song()
        track = None
        if song.get("file"):
            track = await asyncio.to_thread(self.repo.get_track_by_path, song["file"])
        output = await self._output_state()
        audio = _parse_audio_format(status.get("audio"))
        bypass = await self._dsd_bypass(song.get("file"))

        state = {
            "connected": True,
            "state": status.get("state", "stop"),
            "elapsed": float(status.get("elapsed") or 0),
            "duration": float(status.get("duration") or (track or {}).get("duration") or 0),
            "volume": self.user_volume,
            "volume_control": self.settings.get("volume_control"),
            "effective_volume": _int_or_none(status.get("volume")),
            "repeat": self.repeat_mode,
            "order": self.order_mode,
            "scope": self.scope.as_dict(),
            "queue_length": _int_or_none(status.get("playlistlength")) or 0,
            "queue_position": _int_or_none(status.get("song")),
            # 終端では曲送りを受け付けない。押しても効かない理由が分かるよう、
            # 画面側でボタンを無効に見せるために返す
            "can_next": not await self.at_queue_end(status),
            "audio": audio,
            "bitrate": _int_or_none(status.get("bitrate")),
            "track": track,
            "raw_file": song.get("file"),
            # 出力を開けなかったときなど。MPD は黙って一時停止するだけなので、
            # 理由を画面に出すために返す
            "error": describe_mpd_error(status.get("error")),
            **output,
            "dsd_output": self.settings.get("dsd_output"),
            # DSD をそのまま送っている曲。音量は 100 に固定し、スライダーを止める
            "volume_locked": bypass,
            # DAC へ実際に送っている形式（DSD64 ネイティブ / DoP / PCM に変換 など）
            "output_format": describe_output_format(
                audio, output.get("output"),
                await asyncio.to_thread(read_alsa_hw_params) if self.outputs else None,
            ),
        }
        self._cached_state = state
        return state

    async def _prepare_output(self) -> None:
        """鳴らし始める前に出力を整える。

        * 前回の失敗（status の error）を消す。残っていると、今回うまく
          鳴っても画面に古いエラーが出続ける。
        * Bluetooth なら、送る形式をいまの接続のサンプリングレートに固定する。
        """
        await self.mpd.clear_error()
        await self._match_bluetooth_stream()

    async def _match_bluetooth_stream(self) -> None:
        """Bluetooth へ送る形式を、いまの接続のサンプリングレートに合わせる。

        bluez-alsa の ALSA プラグインは、再生側が求めるサンプリングレートが
        接続中のものと違うと、コーデックを設定し直す（A2DP の再構成）。
        NW-ZX300 の Bluetooth 受信はこの再構成を受け付けず（AVDTP の OPEN を
        Bad State で拒否する）、両方の画面に「LDAC で接続中」と出たまま、
        音を送れなくなる。ZX300 とは LDAC 48 kHz で繋がるので、44.1 kHz の
        曲を鳴らすたびにこれが起きていた（2026-09-23、実機で再現）。

        接続を曲に合わせるのをやめ、MPD の出力を接続に合わせる（変換は MPD
        が行う）。接続のレートは機器ごと・接続ごとに違いうるので、鳴らし
        始めるたびに読み直す。
        """
        if self.outputs is None or self.bluetooth is None:
            return
        try:
            active = await self.outputs.active()
            if not active or not active.get("bluetooth"):
                return
            info = await self.bluetooth.codec_info(fresh=True)
            rate = (info or {}).get("samplerate")
            if not rate:
                return   # 繋がっていない。開けなかったことは MPD の error で知らせる
            channels = (info or {}).get("channels") or 2
            await self.outputs.pin_format(int(active["id"]), f"{rate}:*:{channels}")
        except MPDUnavailable:
            raise
        except Exception:
            # 合わせられなくても再生は試す（接続とレートが一致していれば鳴る）
            log.warning("Bluetooth へ送る形式を合わせられませんでした", exc_info=True)

    async def _bluetooth_output(self) -> bool:
        """いま音を出している先が Bluetooth か。"""
        if self.outputs is None:
            return False
        try:
            active = await self.outputs.active()
        except Exception:
            return False
        return bool(active and active.get("bluetooth"))

    async def _output_state(self) -> dict[str, Any]:
        """いまどこへ音を出しているか。Bluetooth ならコーデックも添える。

        再生中画面に「SBC で接続中」のように出すために使う。コーデックの
        読み出しは数秒キャッシュされるので、状態を配信するたびに D-Bus を
        叩くことにはならない。
        """
        if self.outputs is None:
            return {"output": None, "bluetooth_codec": None}
        try:
            active = await self.outputs.active()
        except Exception:
            log.debug("出力先を取得できませんでした", exc_info=True)
            return {"output": None, "bluetooth_codec": None}

        codec = None
        if active and active.get("bluetooth") and self.bluetooth is not None:
            info = await self.bluetooth.codec_info()
            codec = (info or {}).get("codec")
        return {"output": active, "bluetooth_codec": codec}

    def state_snapshot(self) -> dict[str, Any]:
        return dict(self._cached_state)

    async def broadcast_state(self) -> None:
        state = await self.build_state()
        self.events.publish("player", state)


_OPEN_FAILED = re.compile(r'Failed to open "([^"]+)"')


def _format_differs(a: dict[str, Any] | None, b: dict[str, Any] | None) -> bool:
    """2 曲で、DAC が同期し直す形式の違いがあるか。

    MPD の Format（例 ``44100:16:2``、DSD は ``dsd64:2``）のうち、サンプリング
    レート（DSD なら ``dsd64`` など）とチャンネル数を比べる。ビット深度は比べない。
    44.1 kHz の 24bit から 16bit へのギャップレスの曲間で、MPD は ALSA の機器を
    開いたまま続けた（どちらも S32_LE で送る。2026-11-29、実機の trigger_time で確認）。
    分からない曲があれば違わないとみなす（ウォームアップを入れる根拠が無い）。
    """
    fa = _rate_and_channels((a or {}).get("format"))
    fb = _rate_and_channels((b or {}).get("format"))
    return bool(fa and fb and fa != fb)


def _rate_and_channels(value: str | None) -> tuple[str, str] | None:
    parts = (value or "").split(":")
    if len(parts) < 2 or not parts[0]:
        return None
    return parts[0], parts[-1]


def _did_not_start(status: dict[str, Any]) -> bool:
    """鳴らし始めようとして、始まらなかったか（出力を開けなかったなど）。"""
    return bool(status.get("error")) or status.get("state") != "play"


def describe_mpd_error(error: str | None) -> str | None:
    """MPD の status の error を、画面に出せる文にする。

    MPD は出力を開けないと、エラーを status に残して一時停止するだけで、
    画面からは「押しても再生が始まらない」としか見えない。
    """
    if not error:
        return None
    opened = _OPEN_FAILED.search(error)
    if opened and opened.group(1) == BLUETOOTH_OUTPUT_NAME:
        return ("Bluetooth 機器へ音を送れませんでした。"
                "機器との接続を切って、つなぎ直してください。")
    if opened:
        return f"「{opened.group(1)}」を開けませんでした。機器の電源と接続を確認してください。"
    return f"再生できませんでした（{error}）"


def _int_or_none(value: Any) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _float_or_none(value: Any) -> float | None:
    try:
        return float(value)
    except (TypeError, ValueError):
        return None


def _parse_audio_format(value: str | None) -> dict[str, Any] | None:
    """MPD の ``audio`` フィールド（``44100:16:2`` 等）を分解する。

    DSD は ``dsd64:2`` の形で来る（MPD 0.24.4 で実測）。``dsd_rate`` に
    64 / 128 … を入れ、``samplerate`` は 1bit のレート（DSD64 なら 2822400）にする。
    """
    if not value:
        return None
    parts = str(value).split(":")
    if len(parts) == 2 and parts[0].lower().startswith("dsd"):
        dsd_rate = _int_or_none(parts[0][3:])
        return {
            "samplerate": dsd_rate * 44100 if dsd_rate else None,
            "bit_depth": 1,
            "is_dsd": True,
            "dsd_rate": dsd_rate,
            "channels": _int_or_none(parts[1]),
            "raw": value,
        }
    if len(parts) < 3:
        return None
    samplerate, bits, channels = parts[0], parts[1], parts[2]
    return {
        "samplerate": _int_or_none(samplerate),
        "bit_depth": _int_or_none(bits),
        "is_dsd": False,
        "dsd_rate": None,
        "channels": _int_or_none(channels),
        "raw": value,
    }


def describe_output_format(
    audio: dict[str, Any] | None,
    output: dict[str, Any] | None,
    hw: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """DAC へ実際に送っている形式を、画面に出せる形にする。

    ``hw`` は ALSA の hw_params（:func:`kotone.outputs.read_alsa_hw_params`）。
    機器を開いているときだけ取れる（一時停止中は MPD が閉じるので取れない）。
    取れないときは MPD の出力設定から推定し、``verified`` を False にする。

    E50 II での実測（2026-10-25）: DSD64 はネイティブで ``DSD_U32_BE`` 88200 Hz、
    DoP で ``S32_LE`` 176400 Hz、PCM 変換で ``S32_LE`` 352800 Hz になる。
    """
    if not audio or not output:
        return None
    hw_format = (hw or {}).get("format") or ""
    hw_rate = (hw or {}).get("rate")
    verified = hw is not None

    if output.get("bluetooth"):
        kind = "pcm_converted" if audio["is_dsd"] else "pcm"
        label = "PCM に変換（Bluetooth）" if audio["is_dsd"] else "PCM（Bluetooth）"
        return {"kind": kind, "label": label, "verified": False, "hw": None}

    if not audio["is_dsd"]:
        rate = hw_rate or audio.get("samplerate")
        label = f"PCM {_khz(rate)}" if rate else "PCM"
        return {"kind": "pcm", "label": label, "verified": verified, "hw": hw}

    dsd = f"DSD{audio['dsd_rate']}" if audio.get("dsd_rate") else "DSD"
    if output.get("dsd_pcm"):
        # MPD は DSD64 を 352.8 kHz の PCM にする（実測）
        rate = hw_rate if verified else (audio.get("samplerate") or 0) // 8 or None
        label = f"PCM {_khz(rate)} に変換" if rate else "PCM に変換"
        return {"kind": "pcm_converted", "label": label, "verified": verified, "hw": hw}
    if verified:
        dop = not hw_format.startswith("DSD_")
    else:
        dop = bool(output.get("dop"))
    if dop:
        return {"kind": "dop", "label": f"{dsd} DoP", "verified": verified, "hw": hw}
    return {"kind": "dsd_native", "label": f"{dsd} ネイティブ", "verified": verified, "hw": hw}


def _khz(rate: int | None) -> str:
    if not rate:
        return ""
    khz = rate / 1000
    return f"{khz:g}kHz" if khz == int(khz) else f"{khz:.1f}kHz"
