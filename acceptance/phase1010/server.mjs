import { readFile } from 'node:fs/promises';
import { createServer } from '../../web/node_modules/vite/dist/node/index.js';

const originPath = '/PBHS_MEMO_CONVERTER/';
const reviewPath = originPath + 'phase7-5-review/';
const local = process.env.VITE_SUPABASE_URL;
const publishable = process.env.VITE_SUPABASE_PUBLISHABLE_KEY;
if (local !== 'http://127.0.0.1:54321' || !publishable) {
  throw new Error('The rehearsal web server requires the disposable loopback project');
}

const review = (await readFile('docs/phase7-5-review/index.html', 'utf8'))
  .replace(/import \{createClient\} from '[^']+supabase-js[^']*';/, 'const {createClient}=window.supabase;')
  .replace('<script type="module">', '<script src="./supabase-isolated.js"></script>\n<script type="module">')
  .replace(/const sb=createClient\('[^']+','[^']+',/,
    () => `const sb=createClient(${JSON.stringify(local)},${JSON.stringify(publishable)},`);
if (review.includes('.supabase.co') || !review.includes('const {createClient}=window.supabase;')) {
  throw new Error('The rehearsal review page is not isolated');
}

const assets = new Map([
  [reviewPath, ['text/html; charset=utf-8', review]],
  [originPath + 'pbhs-design-tokens.css', ['text/css', await readFile('docs/pbhs-design-tokens.css')]],
  [reviewPath + 'immutable-source-state.js', ['text/javascript', await readFile('docs/phase7-5-review/immutable-source-state.js')]],
  [reviewPath + 'supabase-isolated.js', ['text/javascript', await readFile('web/node_modules/@supabase/supabase-js/dist/umd/supabase.js')]],
]);

const app = await createServer({
  root: 'web',
  server: {host: '127.0.0.1', port: 5173, strictPort: true},
  plugins: [{
    name: 'isolated-memo-review',
    configureServer(server) {
      server.middlewares.use((request, response, next) => {
        const asset = assets.get(request.url.split('?', 1)[0]);
        if (request.method !== 'GET' || !asset) return next();
        response.setHeader('Content-Type', asset[0]);
        response.end(asset[1]);
      });
    },
  }],
});
await app.listen();
