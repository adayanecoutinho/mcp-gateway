// Builds src/content/docs and public/assets (both gitignored) from an explicit list of
// repository files. A file that is not in PAGES is never published: links to it go to GitHub.
import fs from 'node:fs';
import path from 'node:path';

export const PAGES = {
  'docs/overview.md': 'index',
  'docs/demo.md': 'demo',
  'ARCHITECTURE.md': 'architecture',
  'docs/decisions.md': 'decisions',
  'docs/quality.md': 'quality',
};
const BASE = '/mcp-gateway/';
const REPO = 'https://github.com/adayanecoutinho/mcp-gateway/';
const ASSETS = 'docs/assets/';
const ASSET_TYPES = /\.(svg|png|jpe?g|webp|gif|mp4|webm|vtt)$/i;
const EXTERNAL = /^(?:[a-z][a-z0-9+.-]*:|\/\/|#)/i;

// Fenced code blocks, inline code and HTML comments. Comments are dropped, code is kept as is.
const LITERAL = /(^(`{3,}|~{3,})[^\n]*\n[\s\S]*?^\2[`~]*[ \t]*$|(?<!`)(`+)(?!`)[^\n]*?(?<!`)\3(?!`)|<!--[\s\S]*?-->)/m;

/** Returns the page body with rewritten links, and the assets it uses. */
export function convert(source, text, root) {
  const assets = new Set();

  const resolve = (target) => {
    const [, file, hash] = target.match(/^([^#]*)(#.*)?$/);
    const repoPath = path.posix.normalize(path.posix.join(path.posix.dirname(source), decodeURI(file)));
    const absolute = path.join(root, repoPath);
    if (repoPath.startsWith('..') || !fs.existsSync(absolute)) {
      throw new Error(`${source}: broken link ${target}`);
    }
    return { repoPath, hash: hash ?? '', isDirectory: fs.statSync(absolute).isDirectory() };
  };

  const link = (target) => {
    if (EXTERNAL.test(target)) return target;
    const { repoPath, hash, isDirectory } = resolve(target);
    if (repoPath.startsWith(ASSETS) && ASSET_TYPES.test(repoPath)) return asset(target);
    if (repoPath in PAGES) {
      const slug = PAGES[repoPath];
      return `${BASE}${slug === 'index' ? '' : `${slug}/`}${hash}`;
    }
    return `${REPO}${isDirectory ? 'tree' : 'blob'}/main/${repoPath}${hash}`;
  };

  const asset = (target) => {
    if (EXTERNAL.test(target)) return target;
    const { repoPath } = resolve(target);
    if (!repoPath.startsWith(ASSETS) || !ASSET_TYPES.test(repoPath)) {
      throw new Error(`${source}: media must be an image or video in ${ASSETS}, got ${target}`);
    }
    assets.add(repoPath);
    return `${BASE}assets/${repoPath.slice(ASSETS.length)}`;
  };

  const srcset = (value) =>
    value.split(',').map((candidate) => {
      const [url, ...descriptor] = candidate.trim().split(/\s+/);
      return [asset(url), ...descriptor].join(' ');
    }).join(', ');

  const rewrite = (markdown) =>
    markdown
      .replace(/(!\[[^\]]*\]\()([^)\s]+)/g, (_, open, target) => open + asset(target))
      .replace(/(?<!!\[[^\]]*)(\]\()([^)\s]+)/g, (_, open, target) => open + link(target))
      .replace(/<[a-z][^>]*>/gi, (tag) =>
        tag.replace(/(\s)(src|srcset|poster|href)=(["'])(.*?)\3/gi, (_, space, name, quote, value) => {
          const change = { srcset, href: link }[name.toLowerCase()] ?? asset;
          return `${space}${name}=${quote}${change(value)}${quote}`;
        }));

  let rest = text;
  let body = '';
  for (let match; (match = LITERAL.exec(rest)); rest = rest.slice(match.index + match[0].length)) {
    body += rewrite(rest.slice(0, match.index));
    if (!match[0].startsWith('<!--')) body += match[0];
  }
  return { body: body + rewrite(rest), assets };
}

export function sync(root, site) {
  const pages = path.join(site, 'src/content/docs');
  const media = path.join(site, 'public/assets');
  for (const folder of [pages, media]) fs.rmSync(folder, { recursive: true, force: true });
  fs.mkdirSync(pages, { recursive: true });

  for (const [source, slug] of Object.entries(PAGES)) {
    const text = fs.readFileSync(path.join(root, source), 'utf8').replaceAll('\r\n', '\n');
    const h1 = text.match(/^# (.+)\n/);
    if (!h1) throw new Error(`${source}: the first line must be an H1`);
    const { body, assets } = convert(source, text.slice(h1[0].length), root);
    const editUrl = `${REPO}blob/main/${source}`;
    fs.writeFileSync(
      path.join(pages, `${slug}.md`),
      `---\ntitle: ${JSON.stringify(h1[1])}\neditUrl: ${editUrl}\n---\n${body}`,
    );
    for (const file of assets) {
      const target = path.join(media, file.slice(ASSETS.length));
      fs.mkdirSync(path.dirname(target), { recursive: true });
      fs.copyFileSync(path.join(root, file), target);
    }
  }
}

if (import.meta.main) {
  sync(path.resolve(import.meta.dirname, '../..'), path.resolve(import.meta.dirname, '..'));
}
