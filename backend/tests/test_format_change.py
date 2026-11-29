"""形式（サンプリングレートなど）が変わる曲間で曲頭を守る処理のテスト。

USB DAC は形式が変わると同期し直し、そのあいだ音が出ない。曲の変わり目では
MPD の ``single oneshot`` で前の曲の終わりに止め、ウォームアップしてから
鳴らす。曲送り・曲戻しでは、移る前にウォームアップする。
"""

from __future__ import annotations

import asyncio

from kotone.db import Database
from kotone.events import EventBus
from kotone.playback import PlaybackController
from kotone.settings import SettingsStore


class QueueMPD:
    """キューと single を持つ MPD のフェイク。"""

    def __init__(self, formats: list[str], *, state: str = "play", song: int = 0) -> None:
        self.items = [
            {"file": f"{i}.flac", "format": fmt, "id": str(100 + i), "pos": str(i)}
            for i, fmt in enumerate(formats)
        ]
        self.state = state
        self.pos = song
        self.single = "0"
        self.volume = 100
        self.elapsed = 0.0
        self.connected = True
        self.calls: list[tuple] = []

    def on_event(self, cb) -> None:  # noqa: ANN001
        pass

    async def status(self) -> dict:
        status = {
            "state": self.state,
            "single": self.single,
            "volume": self.volume,
            "elapsed": self.elapsed,
            "playlistlength": len(self.items),
        }
        if self.state != "stop":
            status["song"] = str(self.pos)
            status["songid"] = self.items[self.pos]["id"]
            if self.pos + 1 < len(self.items):
                status["nextsong"] = str(self.pos + 1)
                status["nextsongid"] = self.items[self.pos + 1]["id"]
        return status

    async def current_song(self) -> dict:
        return dict(self.items[self.pos]) if self.state != "stop" else {}

    async def song_at(self, position: int) -> dict | None:
        if 0 <= position < len(self.items):
            return dict(self.items[position])
        return None

    async def song_by_id(self, song_id) -> dict | None:  # noqa: ANN001
        return next((dict(i) for i in self.items if i["id"] == str(song_id)), None)

    async def clear_error(self) -> None:
        pass

    async def set_volume(self, v: int) -> None:
        self.volume = v
        self.calls.append(("setvol", v))

    async def set_single(self, enabled: bool) -> None:
        self.single = "1" if enabled else "0"
        self.calls.append(("single", self.single))

    async def set_single_oneshot(self) -> None:
        self.single = "oneshot"
        self.calls.append(("single", "oneshot"))

    async def play(self, position: int | None = None) -> None:
        if position is not None:
            self.pos = position
            self.elapsed = 0.0
        self.state = "play"
        self.calls.append(("play", position))

    async def pause(self, paused: bool | None = None) -> None:
        self.state = "pause" if paused else "play"
        self.calls.append(("pause", paused))

    async def seek(self, seconds: float) -> None:
        self.elapsed = seconds
        self.calls.append(("seek", seconds))

    async def next(self) -> None:
        self.pos += 1
        self.calls.append(("next",))

    async def previous(self) -> None:
        self.pos -= 1
        self.calls.append(("previous",))

    def finish_song_in_oneshot(self) -> None:
        """MPD 0.24.4 の single oneshot: 曲が終わると次の曲の先頭で一時停止する。"""
        assert self.single == "oneshot"
        self.pos += 1
        self.elapsed = 0.0
        self.state = "pause"
        self.single = "0"

    @property
    def kinds(self) -> list[str]:
        return [c[0] for c in self.calls]


class NoTracks:
    def get_track_by_path(self, path: str) -> None:
        return None

    def scope_label(self, kind: str, scope_id: str | None) -> str:
        return "test"


def _controller(mpd: QueueMPD, db: Database, settings: SettingsStore,
                warmup_ms: int = 20) -> PlaybackController:
    settings.set("startup_warmup_ms", warmup_ms)
    settings.set("volume_control", "external")
    settings.set("loudness_enabled", False)
    ctrl = PlaybackController(mpd, db, NoTracks(), settings, EventBus())
    # 動いている KOTONE と同じく、いまの音量を自分で入れた値として覚えている
    ctrl._expected_volume = mpd.volume
    return ctrl


async def _observe(ctrl: PlaybackController) -> None:
    """MPD から player イベントが届いたときの処理を模す。"""
    await ctrl._on_mpd_event({"player"})


# ------------------------------------------------------- 曲の終わりで止める構え


async def test_arms_oneshot_when_next_song_changes_rate(db, settings) -> None:
    mpd = QueueMPD(["44100:16:2", "96000:24:2"])
    ctrl = _controller(mpd, db, settings)

    await _observe(ctrl)

    assert mpd.single == "oneshot"
    assert ctrl._format_stop == ("100", "101")


async def test_bit_depth_change_alone_does_not_arm(db, settings) -> None:
    """レートが同じなら、MPD は 24bit と 16bit の曲間で機器を開き直さない（実機）。"""
    mpd = QueueMPD(["44100:24:2", "44100:16:2"])
    ctrl = _controller(mpd, db, settings)

    await _observe(ctrl)

    assert mpd.single == "0"


async def test_channel_change_arms(db, settings) -> None:
    mpd = QueueMPD(["44100:16:1", "44100:16:2"])
    ctrl = _controller(mpd, db, settings)

    await _observe(ctrl)

    assert mpd.single == "oneshot"


async def test_dsd_to_pcm_arms(db, settings) -> None:
    mpd = QueueMPD(["dsd64:2", "44100:16:2"])
    ctrl = _controller(mpd, db, settings)

    await _observe(ctrl)

    assert mpd.single == "oneshot"


async def test_same_format_leaves_gapless_alone(db, settings) -> None:
    mpd = QueueMPD(["44100:16:2", "44100:16:2"])
    ctrl = _controller(mpd, db, settings)

    await _observe(ctrl)

    assert mpd.single == "0"
    assert ("single", "oneshot") not in mpd.calls


async def test_disarms_when_next_song_no_longer_differs(db, settings) -> None:
    mpd = QueueMPD(["44100:16:2", "96000:24:2"])
    ctrl = _controller(mpd, db, settings)
    await _observe(ctrl)
    assert mpd.single == "oneshot"

    # キューが変わり、次の曲が同じ形式になった
    mpd.items[1]["format"] = "44100:16:2"
    await ctrl._on_mpd_event({"playlist"})

    assert mpd.single == "0"
    assert ctrl._format_stop is None


async def test_disarm_restores_repeat_one(db, settings) -> None:
    mpd = QueueMPD(["44100:16:2", "96000:24:2"])
    ctrl = _controller(mpd, db, settings)
    await _observe(ctrl)

    ctrl.repeat_mode = "one"     # 1 曲リピートなら次の曲へ移らない
    await ctrl._on_mpd_event({"options"})

    assert mpd.single == "1"


async def test_no_arm_without_warmup(db, settings) -> None:
    """ウォームアップが 0 なら、止めても曲間が延びるだけなので構えない。"""
    mpd = QueueMPD(["44100:16:2", "96000:24:2"])
    ctrl = _controller(mpd, db, settings, warmup_ms=0)

    await _observe(ctrl)

    assert mpd.single == "0"


async def test_no_arm_when_format_unknown(db, settings) -> None:
    mpd = QueueMPD(["44100:16:2", "96000:24:2"])
    del mpd.items[1]["format"]
    ctrl = _controller(mpd, db, settings)

    await _observe(ctrl)

    assert mpd.single == "0"


# ------------------------------------------- 止まったところでウォームアップ


async def test_oneshot_stop_is_followed_by_warmup(db, settings) -> None:
    mpd = QueueMPD(["44100:16:2", "96000:24:2", "96000:24:2"])
    ctrl = _controller(mpd, db, settings)
    await _observe(ctrl)
    mpd.calls.clear()

    mpd.finish_song_in_oneshot()
    await _observe(ctrl)

    # 無音にしてから次の曲を鳴らし、DAC が同期し直したら曲頭へ戻す
    assert mpd.kinds[:3] == ["setvol", "play", "seek"]
    assert mpd.calls[0] == ("setvol", 0)
    assert mpd.calls[1] == ("play", 1)
    assert mpd.calls[2] == ("seek", 0)
    assert mpd.state == "play"
    assert mpd.volume == 100
    # 次（96k → 96k）は同じ形式なので構えない
    assert mpd.single == "0"
    assert ctrl._format_stop is None


async def test_rearms_for_the_following_change(db, settings) -> None:
    mpd = QueueMPD(["44100:16:2", "96000:24:2", "44100:16:2"])
    ctrl = _controller(mpd, db, settings)
    await _observe(ctrl)

    mpd.finish_song_in_oneshot()
    await _observe(ctrl)

    assert mpd.single == "oneshot"
    assert ctrl._format_stop == ("101", "102")


async def test_options_event_first_keeps_the_arm(db, settings) -> None:
    """single が 0 に戻った知らせが、曲が変わった知らせより先に届いても取りこぼさない。"""
    mpd = QueueMPD(["44100:16:2", "96000:24:2", "96000:24:2"])
    ctrl = _controller(mpd, db, settings)
    await _observe(ctrl)

    mpd.finish_song_in_oneshot()
    await ctrl._sync_format_change_stop()      # options だけ先に届いた
    assert ctrl._format_stop == ("100", "101")
    mpd.calls.clear()
    await _observe(ctrl)

    assert mpd.calls[:3] == [("setvol", 0), ("play", 1), ("seek", 0)]


async def test_user_pause_then_song_change_does_not_start_playback(db, settings) -> None:
    """一時停止中に曲を移しただけなら、勝手に鳴らし始めない。"""
    mpd = QueueMPD(["44100:16:2", "96000:24:2"])
    ctrl = _controller(mpd, db, settings)
    await _observe(ctrl)

    mpd.state = "pause"
    await _observe(ctrl)          # 利用者が一時停止した
    mpd.pos = 1                   # 一時停止のまま次の曲へ
    mpd.calls.clear()
    await _observe(ctrl)

    assert "play" not in mpd.kinds
    assert mpd.state == "pause"


# ------------------------------------------------------ 曲送り・曲戻し


async def test_next_to_other_rate_warms_up(db, settings) -> None:
    mpd = QueueMPD(["44100:16:2", "96000:24:2"])
    ctrl = _controller(mpd, db, settings)

    await ctrl.next()

    assert "next" not in mpd.kinds
    assert mpd.calls[-4:-1] == [("setvol", 0), ("play", 1), ("seek", 0)]
    assert mpd.volume == 100


async def test_next_to_same_rate_uses_mpd_next(db, settings) -> None:
    mpd = QueueMPD(["44100:16:2", "44100:16:2"])
    ctrl = _controller(mpd, db, settings)

    await ctrl.next()

    assert mpd.kinds == ["next"]


async def test_next_while_paused_is_untouched(db, settings) -> None:
    """一時停止中はデバイスを閉じているので、曲送りでは何もしない（再開時の扱い）。"""
    mpd = QueueMPD(["44100:16:2", "96000:24:2"], state="pause")
    ctrl = _controller(mpd, db, settings)

    await ctrl.next()

    assert mpd.kinds == ["next"]


async def test_previous_to_other_rate_warms_up(db, settings) -> None:
    mpd = QueueMPD(["96000:24:2", "44100:16:2"], song=1)
    ctrl = _controller(mpd, db, settings)

    await ctrl.previous()

    assert "previous" not in mpd.kinds
    assert ("play", 0) in mpd.calls
    assert mpd.calls[mpd.calls.index(("play", 0)) + 1] == ("seek", 0)


async def test_start_with_warmup_while_playing_other_rate(db, settings) -> None:
    """再生中に形式の違う曲を選んだときも、ウォームアップする。"""
    mpd = QueueMPD(["44100:16:2", "44100:16:2", "96000:24:2"])
    ctrl = _controller(mpd, db, settings)

    await ctrl._start_with_warmup(2)

    assert mpd.calls[:3] == [("setvol", 0), ("play", 2), ("seek", 0)]


async def test_start_with_warmup_while_playing_same_rate(db, settings) -> None:
    mpd = QueueMPD(["44100:16:2", "44100:16:2", "44100:16:2"])
    ctrl = _controller(mpd, db, settings)

    await ctrl._start_with_warmup(2)

    assert mpd.kinds == ["play"]


# ------------------------------------- ウォームアップ中に届く曲の変わった知らせ


async def test_song_change_event_during_warmup_keeps_silence(db, settings) -> None:
    """ウォームアップが別の曲へ移ると、その知らせが無音の最中に届く。

    以前はここで曲の変わり目の音量フェードが始まり、曲頭へ戻す前に 0 から
    100 まで上がって、先行再生が聴こえていた（2026-11-29、実機で観測）。
    """
    mpd = QueueMPD(["44100:16:2", "44100:16:2"], state="pause")
    ctrl = _controller(mpd, db, settings, warmup_ms=30)
    ctrl._last_song_id = "100"
    original_play = mpd.play

    async def play_and_notify(position=None):  # noqa: ANN001
        await original_play(position)
        await ctrl._on_mpd_event({"player"})    # idle の知らせが sleep 中に届く
        await asyncio.sleep(0.05)               # フェードが走るなら走りきる時間

    mpd.play = play_and_notify
    await ctrl._start_with_warmup(1)

    seek_at = mpd.calls.index(("seek", 0))
    assert [c for c in mpd.calls[:seek_at] if c[0] == "setvol"] == [("setvol", 0)]
    assert mpd.volume == 100     # 曲頭へ戻したあとで音量を入れる
