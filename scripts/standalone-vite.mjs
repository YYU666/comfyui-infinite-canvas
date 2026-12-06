import { createHash } from 'node:crypto';
import { readFileSync, readdirSync, writeFileSync } from 'node:fs';
import { join, relative } from 'node:path';
import { execFileSync } from 'node:child_process';

const allowed = new Set(['MIT', 'BSD-2-Clause', 'BSD-3-Clause', 'ISC', 'Apache-2.0', '0BSD', 'CC0-1.0']);

export function standaloneDistribution() {
  const { version, base } = JSON.parse(readFileSync('standalone-release.json', 'utf8'));
  let commit;
  let inventory;
  const git = (...args) => execFileSync('git', args, { encoding: 'utf8' }).trim();
  return {
    name: 'standalone-preview-distribution',
    buildStart() {
      if (git('status', '--porcelain=v1')) this.error('Build the standalone distribution from a clean commit.');
      commit = git('rev-parse', 'HEAD');
    },
    generateBundle(_, bundle) {
      const packages = new Set();
      for (const item of Object.values(bundle)) {
        if (item.type !== 'chunk') continue;
        for (const id of Object.keys(item.modules)) {
          const match = id.replaceAll('\\', '/').match(/^(.*\/node_modules\/(?:@[^/]+\/)?[^/?\0]+)\//);
          if (match) packages.add(match[1].replace(/^\0/, ''));
        }
      }
      inventory = [];
      const lock = JSON.parse(readFileSync('package-lock.json', 'utf8')).packages;
      for (const root of packages) {
        const { name, version, license } = JSON.parse(readFileSync(join(root, 'package.json'), 'utf8'));
        if (!license?.replace(/[()]/g, '').split(/\s+AND\s+/).every(item => allowed.has(item))) this.error('Review the redistribution license for ' + name + ': ' + license);
        if (!Object.entries(lock).some(([key, row]) => (key === 'node_modules/' + name ||
          key.endsWith('/node_modules/' + name)) && row.version === version && row.license === license)) {
          this.error('Browser dependency does not match package-lock.json: ' + name);
        }
        const files = readdirSync(root, { withFileTypes: true })
          .filter(file => file.isFile() && /^(licen[cs]e|copying|copyright|notice)([._-].+)?$/i.test(file.name))
          .map(file => file.name).sort();
        if (!files.some(file => /^(licen[cs]e|copying)/i.test(file))) this.error('Missing license text for ' + name);
        const paths = files.map(file => {
          const fileName = 'licenses/' + name + '/' + version + '/' + file;
          this.emitFile({ type: 'asset', fileName, source: readFileSync(join(root, file)) });
          return fileName;
        });
        inventory.push({ name, version, license, paths });
      }
      inventory.sort((left, right) => left.name.localeCompare(right.name) || left.version.localeCompare(right.version));
    },
    writeBundle({ dir }) {
      if (git('rev-parse', 'HEAD') !== commit || git('status', '--porcelain=v1')) {
        this.error('The source changed during the standalone build.');
      }
      const entries = [];
      for (const file of readdirSync(dir, { recursive: true, withFileTypes: true })) {
        if (!file.isFile() || file.name === 'standalone-preview.json') continue;
        const path = join(file.parentPath ?? file.path, file.name);
        const name = relative(dir, path).replaceAll('\\', '/');
        const sha256 = createHash('sha256').update(readFileSync(path)).digest('hex');
        entries.push([name, sha256]);
      }
      entries.sort(([left], [right]) => left < right ? -1 : left > right ? 1 : 0);
      const files = Object.fromEntries(entries);
      const marker = { version, base, commit, inventory, files };
      writeFileSync(join(dir, 'standalone-preview.json'), JSON.stringify(marker, null, 2) + '\n');
    },
  };
}
