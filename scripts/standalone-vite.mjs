import { readFileSync, readdirSync } from 'node:fs';
import { join } from 'node:path';
import { execFileSync } from 'node:child_process';

const allowed = new Set(['MIT', 'BSD-2-Clause', 'BSD-3-Clause', 'ISC', 'Apache-2.0', '0BSD', 'CC0-1.0']);

export function standaloneDistribution() {
  return {
    name: 'standalone-preview-distribution',
    generateBundle(_, bundle) {
      const packages = new Set();
      for (const item of Object.values(bundle)) {
        if (item.type !== 'chunk') continue;
        for (const id of Object.keys(item.modules)) {
          const match = id.replaceAll('\\', '/').match(/^(.*\/node_modules\/(?:@[^/]+\/)?[^/?\0]+)\//);
          if (match) packages.add(match[1].replace(/^\0/, ''));
        }
      }
      const inventory = [];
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
      const commit = execFileSync('git', ['rev-parse', 'HEAD'], { encoding: 'utf8' }).trim();
      this.emitFile({ type: 'asset', fileName: 'standalone-preview.json',
        source: JSON.stringify({ version: process.env.npm_package_version, commit, inventory }, null, 2) + '\n' });
    },
  };
}
