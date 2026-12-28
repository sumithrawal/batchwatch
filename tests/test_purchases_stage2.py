"""Stage 2 for strips and cartons: when it is asked, what it may cost, what is logged. No network: a fake transport answers."""
import io
import json

import cv2
import httpx
import numpy as np
import pytest
from PIL import Image

from app.cascade.vision_stage import ResponseCache, VisionStage
from app.purchases import api, pipeline, stage2, store
from app.purchases.read_text import Read
from scripts import run_stage2

CFG = pipeline.load_purchase_config()
ON = {**CFG, "stage2": {**CFG["stage2"], "enabled": True}}
ANSWER = {"product": "Examplol 500", "batch": "EXL24017", "mfg": "03/2025", "exp": "02/2027", "mrp": "45.50"}


class Model:
    """A fake provider: answers every field it is asked for and keeps the requests."""

    def __init__(self, *replies, usage=(9000, 1500)):
        self.replies, self.usage, self.bodies = list(replies), usage, []

    def __call__(self, request):
        body = json.loads(request.content)
        self.bodies.append(body)
        names = body["response_format"]["json_schema"]["schema"]["required"]
        text = json.dumps({n: {"value": ANSWER[n], "confidence": 0.95} for n in names})
        reply = self.replies.pop(0) if self.replies else text
        if isinstance(reply, (int, Exception)):
            if isinstance(reply, Exception):
                raise reply
            return httpx.Response(reply, json={})
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": reply}}],
                                         "usage": {"prompt_tokens": self.usage[0], "completion_tokens": self.usage[1]}})

    def stage(self, cfg=ON, **kw):
        return stage2.build(cfg, transport=httpx.MockTransport(self), **kw)


@pytest.fixture(autouse=True)
def key(monkeypatch):
    monkeypatch.setenv("META_API_KEY", "test-secret")


def _strip(*lines):
    img = np.full((620, 1000, 3), (235, 235, 200), np.uint8)
    for i, t in enumerate(lines):
        cv2.putText(img, t, (30, 90 + i * 110), cv2.FONT_HERSHEY_SIMPLEX, 1.5, (20, 20, 20), 3)
    return cv2.imencode(".jpg", img)[1].tobytes()


NO_BATCH = _strip("EXAMPLOL 500", "EXP 03/2027")


def _step(read):
    return [s for s in read.steps if s.startswith("stage2")]


def test_it_is_off_by_default():
    assert CFG["stage2"]["enabled"] is False and stage2.build(CFG) is None
    api._default_reader.cache_clear()
    read = api._default_reader()(NO_BATCH, "strip")
    assert _step(read) == [] and read.cost_inr == 0 and read.rows[0]["read_path"] == "manual"
    for bad in (None, 0, -1, True, "1"):
        with pytest.raises(ValueError):
            stage2.build({"stage2": {**ON["stage2"], "max_inr_per_photo": bad}})


def test_only_a_missing_or_hard_to_read_batch_asks():
    sure, unsure = Read("A1", "A1", 0.80, "ocr"), Read("A1", "A1", 0.79, "ocr")
    assert stage2.why(ON, "strip", None) == "batch missing" and "0.79" in stage2.why(ON, "carton", unsure)
    assert stage2.why(ON, "strip", sure) is None and stage2.why(ON, "bill", None) is None
    m = Model()
    read = pipeline.read_upload(_strip("EXAMPLOL 500", "B.No. EXL24017"), "strip", ON, vision=m.stage())
    assert m.bodies == [] and _step(read) == [] and read.cost_inr == 0      # expiry is missing, but the batch was read


def test_a_missing_batch_is_read_once_and_the_cost_is_logged(conn, tmp_path):
    m = Model()
    read = pipeline.read_upload(NO_BATCH, "strip", ON, vision=m.stage())
    row, body = read.rows[0], m.bodies[0]
    assert len(m.bodies) == 1 and body["max_tokens"] == 8000 and body["reasoning_effort"] == "low"
    assert (row["batch_norm"], row["read_path"]) == ("EXL24017", "vision")
    assert row["field_confidence"]["batch"] == {"path": "vision", "confidence": 0.95, "calibrated": False}
    want = (9000 * 0.07 + 1500 * 0.35) / 1e6 * 92.31
    assert read.cost_inr == pytest.approx(want)
    assert _step(read) == [f"stage2: batch missing; meta/muse-ember-1.1, 9000 + 1500 tokens, ₹{want:.4f}"]
    assert "EXL24017" not in str(read.steps)
    pid = store.save(conn, read, tmp_path)[0]
    assert float(store.get(conn, pid)["cost_inr"]) == pytest.approx(want, abs=1e-4)
    url = body["messages"][1]["content"][1]["image_url"]["url"]
    import base64
    sent = Image.open(io.BytesIO(base64.b64decode(url.removeprefix("data:image/jpeg;base64,"))))
    assert sent.size == (1000, 620) and sent.mode == "RGB" and not sent.getexif()


def test_a_photo_that_names_a_person_is_never_sent():
    m = Model()
    read = pipeline.read_upload(_strip("EXAMPLOL 500", "Patient: TEST PERSON"), "strip", ON, vision=m.stage())
    assert m.bodies == [] and read.cost_inr == 0 and "not sent" in _step(read)[0]


def test_no_request_is_sent_that_could_pass_the_cap():
    m = Model()
    tight = {**ON, "stage2": {**ON["stage2"], "max_inr_per_photo": 0.20}}   # 8000 output tokens alone can cost ₹0.26
    read = pipeline.read_upload(NO_BATCH, "strip", tight, vision=m.stage(tight))
    assert m.bodies == [] and read.cost_inr == 0 and _step(read)[0].endswith("cost_cap")
    assert read.rows[0]["read_path"] == "manual"                            # the person is asked, as without Stage 2


def test_the_retry_after_bad_json_counts_against_the_same_cap():
    dear = Model("not json", usage=(9000, 8000))                             # ₹0.32 spent: a second request might not fit
    read = pipeline.read_upload(NO_BATCH, "strip", ON, vision=dear.stage())
    assert len(dear.bodies) == 1 and _step(read)[0].endswith("cost_cap") and 0.3 < read.cost_inr < 0.5
    cheap = Model("not json")
    read = pipeline.read_upload(NO_BATCH, "strip", ON, vision=cheap.stage())
    assert len(cheap.bodies) == 2 and read.rows[0]["batch_norm"] == "EXL24017" and read.cost_inr < 0.5


@pytest.mark.parametrize("problem, says", [(503, "rate_limited"), (httpx.ReadTimeout("slow"), "rate_limited"),
                                           (401, "auth_error")])
def test_a_failed_call_is_not_repeated_and_the_purchase_is_kept(problem, says):
    m = Model(problem, problem)
    read = pipeline.read_upload(NO_BATCH, "strip", ON, vision=m.stage())
    assert len(m.bodies) == 1 and _step(read)[0].endswith(says) and read.rows[0]["read_path"] == "manual"


def test_uploads_leave_no_cached_answer(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    pipeline.read_upload(NO_BATCH, "strip", ON, vision=Model().stage(ON))
    assert list(tmp_path.rglob("*")) == []


def test_a_cap_needs_an_output_limit():
    s = Model().stage()
    with pytest.raises(ValueError):
        VisionStage(s.spec, s.cfg, max_inr=1.0)


def test_the_trial_plans_without_a_call_and_reports_against_the_label(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(pipeline, "load_purchase_config", lambda: CFG)
    photo = tmp_path / "data/photos/strip/strip_examplol_01_a.jpg"
    photo.parent.mkdir(parents=True)
    photo.write_bytes(NO_BATCH)
    (tmp_path / "data/labels").mkdir()
    item = {"product": "Examplol 500", "batch": "EXL24O17", "mfg": None, "exp": "03/2027", "mrp": None}
    (tmp_path / "data/labels/purchases.jsonl").write_text(json.dumps(
        {"photo": "strip/strip_examplol_01_a.jpg", "input_type": "strip", "items": [item]}) + "\n")
    m = Model()
    stage = m.stage(force=True, cache=ResponseCache(tmp_path / "cache"))
    assert run_stage2.main([str(photo), "--plan"], stage) == []
    for args in ([], ["--max-inr", "0.1"]):
        with pytest.raises(SystemExit):
            run_stage2.main([str(photo), *args], stage)
    assert m.bodies == [] and "expected about" in capsys.readouterr().out
    for _ in range(2):
        out = run_stage2.main([str(photo), "--max-inr", "1", "--no-mlflow"], stage)
    text = capsys.readouterr().out
    assert len(m.bodies) == 1 and out[0]["scores"]["batch"] == [False]      # O for 0 is a wrong batch
    assert "| batch | EXL24017 | vision | 0.95 | EXL24O17 | NO |" in text and "| mfg |" in text
