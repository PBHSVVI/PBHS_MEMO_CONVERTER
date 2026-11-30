import { readFile, writeFile } from 'node:fs/promises';
import { randomBytes } from 'node:crypto';
import { createServer } from '../../web/node_modules/vite/dist/node/index.js';
import { createClient } from '../../web/node_modules/@supabase/supabase-js/dist/index.mjs';

const local = process.env.MEMO_PHASE1010_LOCAL_URL;
if (new URL(local).hostname !== '127.0.0.1') throw new Error('Isolated application URL is not local');
const admin = createClient(local, process.env.MEMO_PHASE1010_LOCAL_ADMIN, { auth: { persistSession: false } });
const client = createClient(local, process.env.MEMO_PHASE1010_LOCAL_PUBLIC, { auth: { persistSession: false } });
const work = process.env.MEMO_PHASE1010_WORK;

function requireResult(data, operation) {
  if (data.error) throw new Error(`${operation} failed (${data.error.code || data.error.status || 'unknown'})`);
  return data.data;
}

const email = `${randomBytes(8).toString('hex')}@example.invalid`;
const password = 'Qz7#' + randomBytes(20).toString('hex');
const actor = requireResult(await admin.auth.admin.createUser({email, password, email_confirm: true}), 'Test user setup').user;
requireResult(await admin.from('department_profiles').insert({user_id: actor.id,
  email, display_name: 'Isolated qualification teacher', role: 'teacher', active: true, must_change_password: false}), 'Test profile setup');
const { user } = requireResult(await client.auth.signInWithPassword({email, password}), 'Teacher sign-in');

async function discloseFailure(error) {
  const response = error?.details?.cause?.context || error?.context;
  const body = response && await response.clone().json().catch(() => ({}));
  const code = [body?.error, body?.code, body?.detail, error?.code].filter(value=>
    typeof value === 'string' && /^[a-z0-9_]{1,70}$/i.test(value));
  return {status: response?.status || 0, code: code.join(' ')};
}

let ready = false;
let diagnostic;
for(let attempt=0;attempt<24;attempt++) {
  const probe = await client.functions.invoke('dispatch-memo',{body:{}});
  diagnostic = await discloseFailure(probe.error);
  if(diagnostic.status===400 && diagnostic.code.includes('invalid_job_id')) {ready=true;break;}
  if(diagnostic.status===401 || diagnostic.status===403) break;
  await new Promise(resolve=>setTimeout(resolve,2000));
}
if(!ready) throw new Error(`Authenticated dispatch preflight did not pass (${diagnostic.status} ${diagnostic.code})`);
console.log('Authenticated dispatch preflight verified');
if (process.argv.includes('--browser-setup')) {
  await writeFile(`${work}/teacher-session.json`, JSON.stringify({email,password}), {mode:0o600});
  process.exit(0);
}

const vite = await createServer({root: 'web', server:{middlewareMode:true}});
try {
  const { createAndDispatchJob } = await vite.ssrLoadModule('/src/lib/memoService.js');
  const { initialFilingDraft, serializeFilingMetadata, suggestedDisplayName } = await vite.ssrLoadModule('/src/lib/filingMetadata.js');
  const filing = {...initialFilingDraft({department:'mathematics', form:3}),
    assessment_type:'examination', paper:1, term:4, year:2026, duration_value:120};
  const sourceName = (await readFile(`${work}/source-name.txt`, 'utf8')).trim();
  const file = new File([await readFile(`${work}/source.pdf`)],sourceName,{type:'application/pdf'});
  const steps = [];
  const originalUUID = crypto.randomUUID;
  crypto.randomUUID = () => process.env.MEMO_PHASE1010_JOB;
  let job;
  try {
    job = await createAndDispatchJob({client,user,file,filingMetadata:serializeFilingMetadata(filing),
      displayName:suggestedDisplayName(filing),onStep:step=>steps.push(step)});
  } catch (error) {
    const {status,code} = await discloseFailure(error);
    throw new Error(`Authorised upload stopped at ${steps.at(-1) || 'file validation'} (${status || 'local'} ${code})`);
  } finally { crypto.randomUUID = originalUUID; }
  if (job.id !== process.env.MEMO_PHASE1010_JOB || job.status !== 'dispatched' || steps.join() !== 'creating,uploading,dispatching,started') {
    throw new Error('The ordinary upload flow did not dispatch the isolated job');
  }
  const stored = requireResult(await client.from('jobs').select('id,status,attempt_count').eq('id',job.id).single(), 'Durable dispatch');
  if (stored.status !== 'dispatched' || stored.attempt_count !== 1) throw new Error('Unverified dispatch state');
  await writeFile(`${work}/upload.json`, JSON.stringify({steps, job_id:job.id, attempt_count:1, authenticated:true}));
  await writeFile(`${work}/teacher-session.json`, JSON.stringify({email,password}), {mode:0o600});
  console.log('Authorised teacher upload and initial dispatch verified');
} finally { await vite.close(); }
