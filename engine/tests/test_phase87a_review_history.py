from __future__ import annotations

import copy
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from engine.src.memo_engine.corrections import apply_confirmed_corrections
from engine.src.memo_engine.post_correction_review import reconcile_post_correction_review
from engine.src.memo_engine.review_history import HISTORY_CATEGORY, HISTORY_OPERATION


def _row(identity, target, block, step, category, working, code):
    return {"id": identity, "confirmation_status": "confirmed", "confirmed_at": f"2026-11-29T12:{step:02}:00+00:00",
            "proposed_patch": {"category": category, "operation": "replace_item_content",
                               "target_id": target, "affected_id": target, "source_block_index": block,
                               "reinterpretation_method": "structured_content_editor",
                               "solution_lines": [working], "expected_total": 1,
                               "mark_points": [{"code": code, "count": 1, "descriptor": "Working",
                                                "source": f"1{code} Working", "semantic": "accuracy"}]}}


def _fixture():
    structure = {"questions": [], "exceptions": []}
    earlier, later = [], []
    for index, target in enumerate(("8.1", "9.4"), start=1):
        structure["questions"].append({"question_id": target, "path": list(map(int, target.split("."))),
                                        "source_page": 1, "source_block_index": index,
                                        "source_character_offset": 20 * index, "printed_marks": 1})
        structure["exceptions"].append({
            "category": "marking_interpretation_review", "affected_id": target, "level": "amber",
            "message": "Older interpretation", "suggestions": [{"guideline_verification": True,
                "source_block_index": index, "source_occurrence": f"{target}@1:{20 * index}"}],
        })
        earlier.append(_row(f"earlier-{index}", target, index, index,
                            "post_correction_source_decision", "P=2T", "CA"))
        later.append(_row(f"later-{index}", target, index, index + 2,
                           "marking_interpretation_review", "y=2x", "A"))
    return structure, earlier, later


def _replay(structure, rows):
    result, applied, issues = apply_confirmed_corrections(structure, {}, rows)
    assert not issues
    reconcile_post_correction_review(result, {}, rows)
    return result, applied


@pytest.mark.parametrize("choice", ["earlier", "later"])
def test_competing_reviews_require_one_owner_confirmation_and_stay_resolved(choice):
    structure, earlier, later = _fixture()
    resolved, _ = _replay(structure, earlier)
    assert not resolved["exceptions"]
    assert len([row for row in resolved["post_correction_review_audit"] if row["reason"] == "superseded_source_review"]) == 2

    rows = earlier + later
    conflicting, _ = _replay(structure, rows)
    decision, = conflicting["exceptions"]
    assert decision["category"] == HISTORY_CATEGORY
    assert [q["content_override"]["solution_lines"] for q in conflicting["questions"]] == [["y=2x"], ["y=2x"]]
    choices = [
        {**{key: value for key, value in member.items() if key not in {"earlier", "later"}},
         "earlier_correction_id": member["earlier"]["correction_id"], "later_correction_id": member["later"]["correction_id"],
         "selected_correction_id": member[choice]["correction_id"], "selected_version": member[choice]}
        for member in decision["suggestions"][0]["members"]
    ]
    resolution = {"id": "confirmed-batch", "confirmation_status": "confirmed", "confirmed_at": "2026-11-29T12:05:00+00:00",
                  "proposed_patch": {"category": HISTORY_CATEGORY, "operation": HISTORY_OPERATION, "members": choices}}
    new_history = rows + [resolution]
    original = copy.deepcopy(new_history)
    first, applied = _replay(structure, new_history)
    second, _ = _replay(structure, new_history)
    assert first == second and new_history == original
    assert not first["exceptions"] and [item["correction_id"] for item in applied] == ["confirmed-batch"]
    assert [q["content_override"]["solution_lines"] for q in first["questions"]] == [choices[0]["selected_version"]["solution_lines"]] * 2
    assert all(row["superseded_by"] == "confirmed-batch" for row in first["correction_overlay"]["history"][:-1])

    invalid = copy.deepcopy(new_history)
    invalid[-1]["proposed_patch"]["members"][1]["selected_version"]["solution_lines"] = ["tampered"]
    rejected, previously_applied, issues = apply_confirmed_corrections(structure, {}, invalid)
    assert not previously_applied and not any(q.get("content_override") for q in rejected["questions"])
    assert issues[0]["category"] == "correction_history_invalid"


def test_old_guideline_warning_is_retired_only_at_the_reviewed_source_occurrence():
    structure, earlier, _ = _fixture()
    independent = copy.deepcopy(structure["exceptions"][0])
    independent["suggestions"][0]["source_occurrence"] = "8.1@2:20"
    structure["exceptions"].append(independent)
    first, _ = _replay(structure, earlier)
    assert first["exceptions"] == [independent]


@pytest.mark.parametrize("destination", ["needs_review", "complete"])
def test_monitor_stops_rendering_processing_before_async_terminal_handoff(destination):
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required for the browser monitor test")
    html = (Path(__file__).resolve().parents[2] / "docs/phase7-5-review/index.html").read_text(encoding="utf-8")
    model = re.search(r"// BEGIN RESILIENT PROCESSING MODEL(.*?)// END RESILIENT PROCESSING MODEL", html, re.S).group(1)
    js = """
    const panels=new Map();
    const $=id=>{if(!panels.has(id))panels.set(id,{classList:new Set(['hide'])});
      const node=panels.get(id);node.classList.remove=node.classList.delete;return node};
    const esc=x=>x, status=()=>{}, log=()=>{}, processingComplete=j=>j.status==='complete';
    let monitorPromise=null,processingTimer=null,processingStartedAt=null,currentJobData=null, focusKey='';
    let structureCache={},normalizedCache={},visualEvidenceCache={};
    let interval=null, cleared=0, polls=0, routeCount=0;
    const setInterval=callback=>{interval=callback;return 7}, clearInterval=id=>{if(id==7){cleared++;interval=null}};
    const nextProcessingPollDelay=()=>1,waitForProcessingPoll=async()=>{};
    const wanted=process.argv[1];
    async function currentJob(signal){
      if(!signal)throw Error('Missing abort signal');
      if(++polls===1)throw Error('temporary network failure');
      return {status: wanted};
    }
    async function resumeFlow(job){
      if(interval||!$('#processingPanel').classList.has('hide')||job.status!==wanted)throw Error('invalid handoff');
      if(structureCache!==null||normalizedCache!==null||visualEvidenceCache!==null)throw Error('stale artifacts');
      await Promise.resolve();
      if(interval)interval();
      if(!$('#processingPanel').classList.has('hide'))throw Error('processing returned');
      routeCount++;
    }
    """ + model + """
    await monitorProcessing();
    console.log(JSON.stringify([routeCount,polls,cleared,monitorPromise]));
    """
    proc = subprocess.run([node, "--input-type=module", "-e", js, destination],
                          text=True, capture_output=True, check=True)
    assert json.loads(proc.stdout) == [1, 2, 1, None]
