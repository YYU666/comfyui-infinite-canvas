import assert from 'node:assert/strict';
import { publicDownloadError, validatePublicVideoUrl, videoDownloadState } from './src/video-download.js';

const sourceUrl = 'https://video.example.com/flower.mp4?clip=first';
assert.equal(validatePublicVideoUrl('5.84 Copy the link and watch 【fixture】' + sourceUrl + '。'), sourceUrl);
assert.equal(validatePublicVideoUrl('Watch (' + sourceUrl + ')'), sourceUrl);
assert.throws(() => validatePublicVideoUrl('file:///private/flower.mp4'), /HTTP/i);
assert.throws(() => validatePublicVideoUrl('https://name:password@video.example.com/flower.mp4'), /账号或密码/);
assert.equal(videoDownloadState({ noteRole: 'videoDownload', downloadStatus: 'done', sourceUrl }).sourceUrl, sourceUrl);
assert.ok(!publicDownloadError(new Error('https://name:password@video.example.com/ failed')).includes('password'));
console.log('VIDEO_URL_CONTRACT_OK current download input and state, CPU-only, no localhost or network');
