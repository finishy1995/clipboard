import { readFile, writeFile, mkdir } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';
import { build } from 'esbuild';

const root = fileURLToPath(new URL('.', import.meta.url));
const { outputFiles } = await build({
  absWorkingDir: root,
  entryPoints: ['src/app.jsx'],
  outdir: 'dist',
  bundle: true,
  minify: true,
  legalComments: 'inline',
  target: ['es2020', 'safari15.4'],
  jsx: 'automatic',
  write: false,
});
const js = outputFiles.find(file => file.path.endsWith('.js')).text;
const css = outputFiles.find(file => file.path.endsWith('.css')).text;
const template = await readFile(new URL('index.html', import.meta.url), 'utf8');
const html = template
  .replace('<!-- styles -->', () => `<style>${css.replace(/<\/style/gi, '<\\/style')}</style>`)
  .replace('<!-- scripts -->', () => `<script>${js.replace(/<\/script/gi, '<\\/script')}</script>`);
await mkdir(new URL('../static/dist/', import.meta.url), { recursive: true });
await writeFile(new URL('../static/dist/index.html', import.meta.url), html);
