import { build } from 'esbuild';
import { readFile, writeFile } from 'node:fs/promises';
import { fileURLToPath } from 'node:url';

const relative = (path) => fileURLToPath(new URL(path, import.meta.url));
const output = '../app/web/vendor/';
const packages = ['axios', '@tanstack/query-core', 'zustand', 'bootstrap'];
const licenses = await Promise.all(packages.map(async (name) => {
  const spec = JSON.parse(await readFile(relative(`node_modules/${name}/package.json`), 'utf8'));
  const license = await readFile(relative(`node_modules/${name}/LICENSE`), 'utf8');
  return `${name} ${spec.version}\n\n${license.trim()}`;
}));

await build({
  entryPoints: [relative('secondary-runtime.js')],
  outfile: relative(`${output}secondary-runtime.js`),
  bundle: true,
  format: 'esm',
  platform: 'browser',
  minify: true,
  banner: { js: '// Build with npm run build in frontend/. See secondary-LICENSE.txt.' },
});
const bootstrap = await readFile(relative('node_modules/bootstrap/dist/css/bootstrap.min.css'), 'utf8');
await writeFile(relative(`${output}secondary-bootstrap.css`), bootstrap.replace(/\/\*# sourceMappingURL=.*?\*\//, '').trimEnd() + '\n');
await writeFile(relative(`${output}secondary-LICENSE.txt`), `${licenses.join('\n\n---\n\n')}\n`);
