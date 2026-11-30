import { readFile, writeFile } from 'node:fs/promises';
import { createClient } from '../../web/node_modules/@supabase/supabase-js/dist/index.mjs';

const base = process.env.MEMO_PHASE1010_LOCAL_URL;
if (base !== 'http://127.0.0.1:54321') throw new Error('Review requires the private application');
const work = process.env.MEMO_PHASE1010_WORK;
const local = createClient(base, process.env.MEMO_PHASE1010_LOCAL_PUBLIC, {auth:{persistSession:false}});
function payload(result, label) {
  if (result.error) throw new Error(`${label} failed (${result.error.code || result.error.status || 'unknown'})`);
  return result.data;
}
payload(await local.auth.signInWithPassword(JSON.parse(await readFile(`${work}/teacher-session.json`, 'utf8'))), 'Sign-in');
const job = process.env.MEMO_PHASE1010_JOB;
const {status} = payload(await local.from('jobs').select('status').eq('id',job).single(), 'Review state');
if (status !== 'needs_review') process.exit(0);
const reviews = payload(await local.from('exceptions').select('id,affected_id,category,suggestions').eq('job_id',job).eq('status','open'), 'Review queue');
const authorized = JSON.parse(Buffer.from(process.env.MEMO_PHASE1010_TEACHER_DECISIONS, 'base64').toString('utf8'));
const matches = reviews.filter(row=>row.category==='source_marking_clarification' && authorized[row.affected_id] &&
  new RegExp(authorized[row.affected_id].reason_pattern,'i').test(row.suggestions?.[0]?.clarification?.reason||''));
const staged = [];
for (const row of matches) {
  const {solution_lines, mark_points} = authorized[row.affected_id];
  const {correction, confirmation_ready} = payload(await local.functions.invoke('submit-correction',{body:{
    job_id:job, exception_id:row.id, input_kind:'typed', typed_text:`Owner-confirmed marking decision for ${row.affected_id}.`,
    content_correction:{target_id:row.affected_id,source_block_index:row.suggestions[0].source_block_index,
      question_text:'',solution_lines,mark_points},
  }}), 'Submit correction');
  if (!confirmation_ready || correction.proposed_patch?.mark_points?.length !== mark_points.length ||
      correction.proposed_patch.target_id !== row.affected_id) throw new Error('Source scope changed during show-back');
  const confirmation = payload(await local.functions.invoke('confirm-correction',{
    body:{correction_id:correction.id,defer_revalidation:true},
  }), 'Confirm correction');
  if (!confirmation.staged) throw new Error('Confirmation did not stage the owner decision');
  staged.push({question:row.affected_id,id:correction.id,preview:correction.display_text});
}
if (!staged.length) process.exit(0);
const resumed = payload(await local.functions.invoke('resume-correction',{body:{job_id:job}}), 'Resume conversion');
if (resumed.status !== 'dispatched') throw new Error('Teacher changes were saved but the job did not dispatch');
await writeFile(`${work}/review.json`,JSON.stringify({confirmed:staged,revalidation_requested:true}));
console.log('Owner decisions staged through the authenticated confirmation path');
