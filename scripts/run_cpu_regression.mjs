import { spawn } from 'node:child_process';
import { once } from 'node:events';
import path from 'node:path';
import { startComfyMock } from '../test-fixtures/comfy-compat-mock.mjs';

const suite = process.argv[2];
if (!['python', 'node', 'browser'].includes(suite)) throw new Error('Usage: node scripts/run_cpu_regression.mjs python|node|browser');
if (process.env.CUDA_VISIBLE_DEVICES !== '-1') throw new Error('Set CUDA_VISIBLE_DEVICES=-1 before running the CPU suites.');
const mock = await startComfyMock('legacy');
try {
  const args = suite === 'python' ? ['scripts/run_python_tests.mjs'] : ['scripts/run_node_tests.mjs', suite];
  const child = spawn(process.execPath, args, {
    env: { ...process.env, H3_COMFY_URL: mock.url, H3_WORKBENCH_TEST_MODE: '1', H3_WORKBENCH_DATA_DIR: path.resolve('.cache/cpu-regression', suite, 'data'), H3_WORKBENCH_RUNTIME_DIR: path.resolve('.cache/cpu-regression', suite, 'runtime'), H3_PROJECTS_ROOT: path.resolve('.cache/cpu-regression', suite, 'projects') },
    stdio: 'inherit',
  });
  const [code] = await once(child, 'exit');
  process.exitCode = code ?? 1;
} finally { await mock.close(); }
