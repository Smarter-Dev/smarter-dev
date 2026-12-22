// Renders raw color + coverage frames: node emoji/render.mjs OUT_DIR [name ...]
import { mkdir,writeFile } from 'node:fs/promises';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { createServer } from 'vite';
import { chromium } from 'playwright-core';
const [outDir,...only]=process.argv.slice(2);if(!outDir)throw new Error('Usage: node emoji/render.mjs OUT_DIR [name ...]');
const step=Number(process.env.STEP??1);
const server=await createServer({root:fileURLToPath(new URL('..',import.meta.url)),logLevel:'error',server:{host:'127.0.0.1',port:0,hmr:false}});
await server.listen();
// ANGLE's OpenGL backend drops whole meshes at random on this NVIDIA driver;
// Vulkan is stable. SOFTWARE=1 is the slow fallback for machines without it.
const browser=await chromium.launch({executablePath:process.env.CHROMIUM??'/usr/bin/chromium',args:process.env.SOFTWARE?['--use-angle=swiftshader','--enable-unsafe-swiftshader']:['--use-angle=vulkan','--enable-features=Vulkan','--enable-gpu','--ignore-gpu-blocklist']});
try{
  const page=await browser.newPage();page.on('pageerror',e=>console.error(e));page.on('console',m=>{if(['error','warning'].includes(m.type()))console.error(m.text().slice(0,400));});
  await page.goto(`http://127.0.0.1:${server.httpServer.address().port}/emoji/stage.html`);
  await page.waitForFunction('window.stageReady',null,{timeout:60000});
  const emotes=await page.evaluate('window.emotes');
  for(const [name,{seconds,frames}] of Object.entries(emotes)){
    if(only.length&&!only.includes(name))continue;
    const dir=join(outDir,name),started=Date.now();await mkdir(dir,{recursive:true});
    for(let i=0;i<frames;i+=step){
      const images=await page.evaluate(([n,u])=>window.renderFrame(n,u),[name,i/frames]);
      for(const [kind,url] of Object.entries(images))await writeFile(join(dir,`${kind}-${String(i).padStart(3,'0')}.png`),Buffer.from(url.split(',')[1],'base64'));
    }
    await writeFile(join(dir,'meta.json'),JSON.stringify({name,seconds,frames}));
    console.log(`${name}: ${Math.ceil(frames/step)} frames, ${((Date.now()-started)/1000).toFixed(1)} s`);
  }
}finally{await browser.close();await server.close();}
