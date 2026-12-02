import {build} from 'esbuild';
import {readFile,writeFile,mkdir} from 'node:fs/promises';
const {outputFiles}=await build({entryPoints:['main.js'],bundle:true,minify:true,format:'iife',write:false,legalComments:'none',target:'es2020'});
const template=await readFile('template.html','utf8');
const libraries=['three','d3-force-3d','d3-binarytree','d3-octree','d3-dispatch','d3-quadtree','d3-timer'];
const license=(await Promise.all(libraries.map(async name=>name+'\n'+await readFile('node_modules/'+name+'/LICENSE','utf8')))).join('\n');
await mkdir('../webui',{recursive:true});
await writeFile('../webui/memory.html',template+'\n<!-- Bundled libraries\n'+license+'\n-->\n<script>'+outputFiles[0].text.replaceAll('</script','<\\/script')+'</script>\n');
