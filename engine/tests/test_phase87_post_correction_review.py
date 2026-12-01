from __future__ import annotations

import copy
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from engine.src.memo_engine.canonical import _blocks_from_segments
from engine.src.memo_engine.mathematical_consistency import CHECKED_FAIL, CHECKED_PASS, check_expression
from engine.src.memo_engine.post_correction_review import reconcile_post_correction_review
from engine.src.memo_engine.semantic import build_semantic_plan


@pytest.mark.parametrize(("source", "canonical"), [
    ("sigma = 19.9", r"\sigma{} = 19.9"),
    (r"P(MS\cap GT\cap BBT')=\frac{10}{250}=\frac{1}{25}=0.04",
     r"P(MS\cap GT\cap BBT')=\frac{10}{250}=\frac{1}{25}=0.04"),
    (r"\\frac{6!\\times 2}{2!2!}=360", r"\frac{6!\times 2}{2!2!}=360"),
    (r"T=\text{R}12\,345{,}67", r"T=\text{R}12\,345{,}67"),
    (r"2<-y\leq5", r"2<-y\leq5"),
])
def test_confirmed_teacher_math_retains_source_and_single_latex_commands(source, canonical):
    refs = {"page": 2, "file_id": "source_1"}
    issues = []
    blocks = _blocks_from_segments("9.2", "primary", [
        {"text": source, "source_ref": refs, "content_role": "solution_working", "teacher_correction_id": "id"},
    ], issues)
    assert issues == []
    assert blocks[0]["type"] == "math"
    assert blocks[0]["math"]["canonical_latex"] == canonical
    assert blocks[0]["math"]["source_text"] == source
    assert blocks[0]["source_refs"] == [refs]


def test_unknown_teacher_math_commands_fail_closed_and_probability_arithmetic_is_checked():
    issues = []
    assert not _blocks_from_segments("9.2", "primary", [
        {"text": r"\\unknown{10}=1", "teacher_correction_id": "id"},
    ], issues)
    assert [issue["category"] for issue in issues] == ["math_plain_text_ambiguous"]
    issues.clear()
    assert not _blocks_from_segments("9.2", "primary", [
        {"text": r"x=12\#345", "teacher_correction_id": "saved"},
    ], issues)
    assert [issue["category"] for issue in issues] == ["math_plain_text_ambiguous"]
    assert check_expression(r"P(MS\cap GT\cap BBT')=\frac{10}{250}=\frac{1}{25}=0.04")[0]["status"] == CHECKED_PASS
    assert check_expression(r"P(MS\cap GT\cap BBT')=\frac{10}{250}=\frac{1}{25}=0.09")[0]["status"] == CHECKED_FAIL


def test_confirmed_scheme_semantics_skip_provider_but_raw_shorthand_does_not():
    def point(notation):
        return {"count": 1, "code": "A", "descriptor": "Evaluated probability", "semantic": "accuracy", "notation": notation}

    resolved, candidates = build_semantic_plan({
        "questions": [{"question_id": "9.2", "mark_points": [point("teacher_scheme_confirmed"), point("teacher_confirmed")]}],
    })
    assert [item["mark_index"] for item in resolved] == [0]
    assert [item["mark_index"] for item in candidates] == [1]


def test_visual_warnings_only_retire_for_the_same_evidence_and_confirmed_scope():
    reading = {"page": 2, "rendered_asset_ref": "crop-a", "transcription": r"$\sigma$"}
    question = {
        "question_id": "9.2", "source_page": 2, "source_block_index": 1,
        "content_override": {"solution_lines": ["sigma = 19.9"]},
        "correction_overlay": {"operation": "replace_item_content", "correction_id": "saved"},
        "mark_points": [{"notation": "teacher_scheme_confirmed", "code": "M"}],
        "visual_evidence": [{**reading, "kind": "answer_working"}],
    }
    issue = {"category": "visual_evidence_uncertain", "affected_id": "9.2", "suggestions": [reading]}
    other_page = {**issue, "suggestions": [{**reading, "page": 3}]}
    distinct = {**issue, "suggestions": [{**reading, "transcription": "sigma = 20.0"}]}
    structure = {"questions": [question], "exceptions": [issue, other_page, distinct]}
    saved = copy.deepcopy(structure["questions"])
    reconcile_post_correction_review(structure, {})
    assert structure["exceptions"] == [other_page, distinct]
    assert structure["questions"] == saved
    assert structure["post_correction_review_audit"][0]["correction_id"] == "saved"
    once = copy.deepcopy(structure)
    reconcile_post_correction_review(structure, {})
    assert structure == once


def test_shared_probability_prompt_proposal_targets_the_parent_and_leaves_both_children():
    line = "9.2 Use your Venn diagram to determine the probability that if a girl is chosen at random, she will like"
    parent = {"question_id": "9.2", "source_page": 4, "source_block_index": 3,
              "source_character_offset": 65, "source_line": line}
    children = [{**parent, "question_id": "9.2.1", "reference_verification": {"decision": "source_issue"},
                 "content_override": {"question_text": "at least two sports"}},
                {**parent, "question_id": "9.2.2"}]
    normalized = {"content": {"pages": [{"page": 4, "effective_text":
                                        "A survey answered by 250 boys\n" + line + "\nwatching:"}]}}
    structure = {"questions": [parent, *children], "exceptions": []}
    reconcile_post_correction_review(structure, normalized)
    decision, = structure["exceptions"]
    assert decision["affected_id"] == "9.2"
    assert decision["suggestions"][0]["source_character_offset"] == 65
    assert "a randomly chosen boy likes watching:" in decision["suggestions"][0]["question_text"]
    assert children[0]["content_override"]["question_text"] == "at least two sports"
    reconcile_post_correction_review(structure, normalized)
    assert structure["exceptions"] == [decision]


def test_review_offers_accept_only_for_complete_proposal_and_routes_math_to_content():
    node = shutil.which("node")
    if not node:
        pytest.skip("Node.js is required")
    page = Path(__file__).resolve().parents[2] / "docs" / "phase7-5-review" / "index.html"
    html = page.read_text(encoding="utf-8")
    render = re.search(r"function renderPostCorrectionDecision[\s\S]+?(?=function renderTeacherDecision)", html).group()
    numbering = re.search(r"function allowNumberingTool[\s\S]+?(?=function configureCorrectionTools)", html).group()
    program = """
    function element(){return {children:[],append(...children){this.children.push(...children)},
     replaceChildren(){this.children=[]}}}
    const host=element(),$=()=>host,document={createElement:element},teacherAction=fn=>fn;
    let submitted=[];
    const readableWorking=value=>value,skipCurrentReview=()=>{},submitContent=value=>submitted.push(value);
    """ + render + numbering + """
    const q={question_id:'9.2',source_page:4,source_block_index:3,source_character_offset:65};
    const hint={...q,teacher_decision:'shared_probability_prompt',question_text:'Choose a boy'};
    const ex={category:'post_correction_source_decision',affected_id:'9.2',suggestions:[hint]};
    const safeMath=allowNumberingTool({category:'mathematical_expression_not_checked'});
    const safeNumbering=allowNumberingTool({category:'question_parent_heading_mismatch'});
    const button=()=>host.children.flatMap(x=>x.children).find(x=>x.id==='acceptDecision');
    renderPostCorrectionDecision(ex,{questions:[{...q,source_page:5},q]});
    button().onclick();
    renderPostCorrectionDecision({...ex,suggestions:[{...hint,teacher_decision:'regression_variables',
     question_text:'',solution_lines:['P = 0.77T + 6.71'],saved_marking:'3A complete scheme'}]},{questions:[q]});
    button().onclick();
    renderPostCorrectionDecision({...ex,suggestions:[{...hint,teacher_decision:'consistent_accuracy',question_text:'',saved_marking:'1A answer'}]},
     {questions:[q]});
    console.log(JSON.stringify([safeMath,safeNumbering,
     submitted.map(x=>[x.question.source_page,x.target,x.questionText,x.solutionLines,x.markingText]),!!button()]));
    """
    outcome = subprocess.run([node, "-e", program], check=True, capture_output=True, text=True)
    assert json.loads(outcome.stdout) == [
        False, True,
        [[4, "9.2", "Choose a boy", [], ""], [4, "9.2", "", ["P = 0.77T + 6.71"], "3A complete scheme"]],
        False,
    ]
