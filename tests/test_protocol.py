import pytest

from custom_components.thinq_laundry_local import protocol as p
from custom_components.thinq_laundry_local.cycle import BLIP, FAILED, FINISHED, STALE, Cycle

from .machine import FRAMES, MODELS

WASHER, DRYER = (p.MODELS[MODELS[kind]] for kind in ("washer", "dryer"))
# What rethink's own tests expect of the same frames: state, minutes left, total, course
EXPECTED = {
    "washer": {
        "EB_RECONNECT_IDLE": ("initial", 0, 0, None),
        "NORMAL_IDLE": ("initial", 46, 46, "normal"),
        "COURSE_TOWELS": ("initial", 61, 61, "towels"),
        "COURSE_SPEEDWASH": ("initial", 15, 15, "speed_wash"),
        "COURSE_RINSE_SPIN": ("initial", 11, 11, "rinse_spin"),
        "COURSE_SMALL_LOAD": ("initial", 45, 45, "small_load"),
        "COURSE_TUB_CLEAN": ("initial", 89, 89, "tub_clean"),
        "SELECTING_TO_WASHING": ("running", 15, 15, "speed_wash"),
        "WASHING": ("running", 14, 15, "speed_wash"),
        "RINSING": ("rinsing", 12, 15, "speed_wash"),
        "SPINNING": ("spinning", 9, 15, "speed_wash"),
        "COMPLETE": ("end", 1, 0, None),
        "PAUSE_UNLOCKS": ("pause", 11, 15, "speed_wash"),
        "DELAY_PENDING_LOCKS_DOOR": ("reserved", None, None, "speed_wash"),
        "APP_POWEROFF": ("power_off", None, None, None),
    },
    "dryer": {
        "EB_IDLE": ("power_off", None, None, None),
        "OFF_TO_INITIAL": ("initial", None, None, None),
        "COURSE_NORMAL": ("initial", 41, 41, "normal"),
        "COURSE_BEDDING": ("initial", 55, 55, "bedding"),
        "SMALL_LOAD_STARTS_DRYING": ("running", 30, 30, "small_load"),
        "STARTS_DRYING": ("running", 57, 57, "normal"),
        "REMAINING_TICKS_DOWN": ("running", 56, 57, "normal"),
        "DRYING_TO_COOLING": ("cooling", 1, None, "normal"),
        "COOLING_TO_OFF_BLIP": ("power_off", None, None, "normal"),
        "OFF_BLIP_TO_END": ("end", None, None, "normal"),
        "END_TO_FINAL_OFF": ("power_off", None, None, None),
        "REMOTE_STARTS_DRYING": ("running", None, None, None),
    },
}


def test_reads_recorded_frames() -> None:
    for kind, model in (("washer", WASHER), ("dryer", DRYER)):
        for name, frame in FRAMES[kind].items():
            status = p.read(model, frame)
            if name in ("RESUME_RELOCKS", "APP_START_COMMAND", "APP_POWEROFF_COMMAND"):
                assert status is None  # a wrong checksum in the recording, and two commands to the machine
                continue
            assert status is not None and status.state is not None, name
            if name in EXPECTED[kind]:
                expected = EXPECTED[kind][name]
                got = (status.state, status.remaining, status.total, status.course)
                assert all(e == g for e, g in zip(expected, got, strict=True) if e is not None or g is None), (name, got)
    assert p.read(WASHER, FRAMES["washer"]["DOOR_OPENS_WHILE_PAUSED"]).door_open is True
    assert p.read(WASHER, FRAMES["washer"]["DOOR_CLOSES_AGAIN"]).door_open is False
    assert p.read(DRYER, FRAMES["dryer"]["STARTS_DRYING"]).error is None


@pytest.mark.parametrize(
    "data",
    ["", "zz", "AA", "AA04BB", "aa0720d81795bb", "aa09207200000010bb", "001122", "AABB" * 400,
     FRAMES["washer"]["WASHING"][:-4] + "00bb", FRAMES["washer"]["WASHING"][:-2]],
)
def test_ignores_everything_else(data) -> None:
    assert p.read(WASHER, data) is None
    assert p.read(DRYER, data) is None


def test_ask_status_is_the_known_message() -> None:
    assert p.parse(p.ask_status("x"))["data"] == "AA0EF0ED1121010000001800B5BB"


# ---- when a load is finished


class Load:
    """Feeds statuses to a Cycle, `minute` by minute."""

    def __init__(self, model=DRYER):
        self.model, self.cycle, self.now, self.news = model, Cycle(), 1e9, []

    def __call__(self, state, left=0, after=1.0):
        self.now += after
        code = next(code for code, name in self.model.states.items() if name == state)
        if (news := self.cycle.feed(p.Status(code, state, left, 60, None), self.now)) is not None:
            self.news.append(news)
        return self

    def frames(self, *names):
        for name in names:
            self.now += 10
            if (news := self.cycle.feed(p.read(self.model, FRAMES[self.model.kind][name]), self.now)) is not None:
                self.news.append(news)
        return self

    def gap(self, seconds, restart=False):
        self.now += seconds
        self.cycle.lost()
        if restart:
            self.cycle = Cycle.restore(self.cycle.as_dict())
        return self


def test_recorded_loads_finish_once() -> None:
    dryer = Load().frames(
        "STARTS_DRYING", "REMAINING_TICKS_DOWN", "DRYING_TO_COOLING", "COOLING_TO_OFF_BLIP", "OFF_BLIP_TO_END", "END_TO_FINAL_OFF"
    )
    assert dryer.news == [FINISHED]
    washer = Load(WASHER).frames("SELECTING_TO_WASHING", "WASHING", "RINSING", "SPINNING", "COMPLETE", "COMPLETE", "EB_RECONNECT_IDLE")
    assert washer.news == [FINISHED]
    assert dryer.frames("EB_IDLE", "COURSE_NORMAL", "OFF_BLIP_TO_END").news == [FINISHED]  # nothing was dried since
    assert dryer.frames("STARTS_DRYING", "OFF_BLIP_TO_END").news == [FINISHED, FINISHED]


def test_not_finished() -> None:
    assert Load()("running", 40)("power_off")("power_off", after=120)("initial")("end").news == []  # switched off
    assert Load()("running", 40)("pause")("pause", after=3600)("initial").news == []
    assert Load()("end")("power_off").news == []  # Home Assistant came in at the end
    assert Load()("reserved", 40)("power_off").news == []  # the delayed start was cancelled


def test_pause_and_wrinkle_care() -> None:
    assert Load()("running", 40)("pause")("running", 39)("cooling", 1)("power_off")("end").news == [FINISHED]
    assert Load()("running", 1)("wrinkle_care")("wrinkle_care", after=600)("end")("power_off").news == [FINISHED]
    assert Load()("running", 1)("end")("wrinkle_care")("end").news == [FINISHED]


def test_error() -> None:
    load = Load()("running", 40)("error")("error")
    assert load.news == [FAILED]
    assert load("running", 40)("end").news == [FAILED, FINISHED]


@pytest.mark.parametrize("restart", [False, True])
def test_missed_the_end(restart) -> None:
    assert Load()("running", 40).gap(3600, restart)("power_off")("end")("power_off").news == [FINISHED]
    assert Load()("running", 40).gap(3600, restart)("end").news == [FINISHED]
    assert Load()("cooling", 1).gap(20, restart)("power_off")("end").news == [FINISHED]
    assert Load()("running", 40).gap(600, restart)("running", 30)("end").news == [FINISHED]
    assert Load()("running", 40).gap(600, restart)("power_off")("power_off", after=BLIP + 1).news == []  # long before the end
    assert Load()("running", 40)("pause").gap(3600, restart)("power_off").news == []
    assert Load()("running", 40).gap(STALE + 3600, restart)("power_off").news == []
    assert Load()("running", 1)("end").gap(5, restart)("end").news == [FINISHED]
