#!/usr/bin/env node
// One-time #3626 cutover tracker. Not an application CLI or CI requirement.
import fs from 'node:fs';
import path from 'node:path';
import {execFileSync} from 'node:child_process';
const [repo, ref, dir] = process.argv.slice(2);
if (!repo || !ref || !dir) { console.error('usage: node reconcile.mjs <application-checkout> <final-commit> <directory-containing-lane-files>'); process.exit(64); }
const git=(...args)=>execFileSync('git',['-C',repo,...args],{encoding:'utf8',maxBuffer:32*1024*1024});
const head=git('rev-parse','--verify',ref+'^{commit}').trim();
const tree=git('ls-tree','-rz','--full-tree',head).split('\0').filter(Boolean);
const actual=new Map(tree.map(record=>{const i=record.indexOf('\t'),meta=record.slice(0,i).split(' ');if(i<0||meta[1]!=='blob')throw Error('non-blob tree entry must be inspected: '+record);return [record.slice(i+1),meta[2]];}));
const all=new Map(), counts={tracked:actual.size,rows:0,done:0,pending:0,added:0,removed:0,changed:0,invalid:0};
function problem(kind, file, value='') {if(kind==='duplicate'||kind==='bad-row')counts.invalid++;else counts[kind]++;console.log([kind,file,value].join('\t'))}
for(let i=1;i<=6;i++) {
  const file='lane-'+i+'.md';
  for(const [line,s] of fs.readFileSync(path.join(dir,file),'utf8').split(/\r?\n/).entries()) {
    if(!s.startsWith('- [')) continue;
    const m=/^- \[([ x])\] `([^`]+)` \| `([0-9a-f]{40})` \| ([^|]+) \| (\S.*)$/.exec(s);
    if(!m){problem('bad-row',file,String(line+1));continue}
    const [,state,p,sha,,decision]=m;
    counts.rows++;
    if(all.has(p)){problem('duplicate',p,file);continue}
    all.set(p,sha);
    if(!actual.has(p)){problem('removed',p,'archive with deletion/rename commit; do not silently erase');continue}
    if(actual.get(p)!==sha){problem('changed',p,sha+' -> '+actual.get(p));continue}
    if(state==='x'){counts.done++}else{problem('pending',p,decision)}
  }
}
for(const [p,sha] of actual)if(!all.has(p))problem('added',p,sha);
console.log(JSON.stringify({head,...counts}));
if(counts.pending||counts.added||counts.removed||counts.changed||counts.invalid)process.exitCode=1;
