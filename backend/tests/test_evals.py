import json

import pytest
from scipy import stats as sps

from ate import datasets, judge, runner
from ate import evaluators as ev
from ate.evaluators import Item


def item(i="a", ref=None, **kw):
    return Item(i, "in", ref, kw)


def test_exact_match_normalises_case_and_space():
    assert ev.ExactMatch().score(item(ref="Hello  World"), "hello world").passed
    assert not ev.ExactMatch().score(item(ref="a"), "b").passed
    assert not ev.ExactMatch(normalise=False).score(item(ref="A"), "a").passed


def test_json_valid_reports_what_is_missing():
    c = ev.JsonValid(required=("total", "date"))
    assert c.score(item(), '{"total": 1, "date": "x"}').passed
    s = c.score(item(), '{"total": 1}')
    assert not s.passed and "date" in s.explanation
    assert "not JSON" in c.score(item(), "{oops").explanation
    assert not c.score(item(), "[1]").passed


def test_field_f1_precision_recall():
    ref = {"vendor": "ACME", "total": 100.0, "date": "2026-01-02", "gstin": "X"}
    out = {"vendor": "acme", "total": 100.004, "date": "2026-01-03", "extra": 1}
    s = ev.FieldF1().score(item(ref=ref), out)
    # 2 correct; precision 2/4, recall 2/4
    assert s.value == pytest.approx(0.5) and not s.passed
    assert "date" in s.explanation and "gstin" in s.explanation
    assert ev.FieldF1().score(item(ref=ref), json.dumps(ref)).value == 1.0
    assert ev.FieldF1().score(item(ref=ref), "nope").value == 0.0


def trace(*tools, tokens=(100, 10), cost=0.5, dur=2e9):
    roots = [{"tool_name": t, "start_ns": k, "children": []} for k, t in enumerate(tools)]
    return {
        "roots": roots,
        "input_tokens": tokens[0],
        "output_tokens": tokens[1],
        "cost_usd": cost,
        "duration_ns": dur,
    }


def test_tool_sequence_strict_and_loose():
    t = trace("a", "b", "c")
    assert ev.ToolSequence(["a", "b", "c"]).score(item(), "", t).passed
    assert not ev.ToolSequence(["a", "c"]).score(item(), "", t).passed
    assert ev.ToolSequence(["a", "c"], strict=False).score(item(), "", t).passed
    assert not ev.ToolSequence(["c", "a"], strict=False).score(item(), "", t).passed
    assert not ev.ToolSequence(["a"]).score(item(), "", None).passed


def test_budget():
    t = trace(tokens=(900, 200), cost=0.5, dur=3e9)
    assert ev.Budget(max_tokens=2000).score(item(), "", t).passed
    s = ev.Budget(max_tokens=1000, max_usd=0.1, max_seconds=2).score(item(), "", t)
    assert not s.passed and s.explanation.count(";") == 2
    assert ev.Budget(max_usd=0.1).score(item(), "", {**t, "cost_usd": None}).passed  # unknown cost


def test_build_rejects_unknown():
    with pytest.raises(KeyError):
        ev.build("nope")
    assert ev.build("regex", pattern=r"\d+").score(item(), "abc 12").passed


def test_dataset_versions_are_content_addressed_and_immutable():
    a = datasets.make("inv", [item("1", ref=1), item("2", ref=2)])
    same = datasets.make("inv", [item("2", ref=2), item("1", ref=1)])
    assert a.version == same.version  # order does not matter
    b = a.with_items(add=[item("3", ref=3)])
    assert b.version != a.version and len(a.items) == 2 and len(b.items) == 3
    assert a.with_items(remove=["1"]).version != a.version
    changed = a.with_items(add=[item("1", ref=99)])
    assert changed.version != a.version and len(changed.items) == 2
    with pytest.raises(ValueError):
        datasets.make("inv", [item("1"), item("1")])
    with pytest.raises(AttributeError):
        a.items = ()  # type: ignore[misc]


def test_run_summary_matches_scipy_and_counts_missing():
    ds = datasets.make("d", [item(str(i), ref="x") for i in range(40)])
    outputs = {
        str(i): ("x" if i < 30 else "y") for i in range(38)
    }  # items 38 and 39 have no output
    res = runner.run(ds, outputs, [ev.ExactMatch()])
    assert res.missing == ["38", "39"]
    s = res.summary("exact_match")
    assert s.n == 40 and s.pass_rate == pytest.approx(30 / 40)
    lo = sps.binomtest(30, 40).proportion_ci(0.95, method="wilson")
    assert s.pass_ci == pytest.approx((lo.low, lo.high), abs=1e-6)
    assert s.ci[0] < s.mean < s.ci[1]


def make_judge(tmp_path, answers):
    j = judge.Judge("quality", "answer is polite", provider=None)  # type: ignore[arg-type]
    rec = {}
    for it, out, ans in answers:
        prompt = judge.PROMPT.format(
            rubric=j.rubric,
            input=json.dumps(it.input),
            reference=json.dumps(it.reference),
            output=json.dumps(out),
        )
        rec[judge.request_hash("recorded", prompt)] = ans
    p = tmp_path / "rec.json"
    p.write_text(json.dumps(rec))
    j.provider = judge.RecordedProvider(p)
    return j


def test_judge_with_recorded_provider(tmp_path):
    it = item("1")
    j = make_judge(tmp_path, [(it, "thanks", '{"pass": true, "reason": "polite"}'),
                              (it, "go away", '{"pass": false, "reason": "rude"}'),
                              (it, "meh", "not json"),
                              (it, "odd", '{"pass": "yes"}')])  # fmt: skip
    assert j.score(it, "thanks").passed and j.score(it, "thanks").explanation == "polite"
    assert j.score(it, "go away").passed is False
    with pytest.raises(judge.JudgeError):
        j.score(it, "meh")  # an unusable answer is an error, not a failed item
    with pytest.raises(judge.JudgeError):
        j.score(it, "odd")  # a non-boolean verdict is never a pass, and never a fail either
    with pytest.raises(KeyError):
        j.score(it, "never recorded")  # an unrecorded request fails loudly
    assert j.version.startswith("1-")
    other = judge.Judge("quality", "answer is rude", provider=None)  # type: ignore[arg-type]
    assert other.version != j.version  # changing the rubric changes the version


def test_agreement_maths():
    jd = [True, True, False, False, True, False, True, True]
    hu = [True, False, False, False, True, True, True, True]
    a = judge.agreement(jd, hu)
    # tp=4 tn=2 fp=1 fn=1: tpr 4/5, tnr 2/3, po 6/8, pe = (5*5 + 3*3)/64
    assert a["tpr"] == pytest.approx(0.8) and a["tnr"] == pytest.approx(2 / 3)
    assert a["kappa"] == pytest.approx((0.75 - 34 / 64) / (1 - 34 / 64))  # 0.4667, worked by hand
    assert a["kappa_ci"][0] <= a["kappa"] <= a["kappa_ci"][1]
    with pytest.raises(ValueError):
        judge.agreement([True], [])
