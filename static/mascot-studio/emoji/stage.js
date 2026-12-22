// Offline stage for the Discord emoji. Uses the studio rig and glass look, but
// no halo, floor glow or bloom: GIF alpha is one bit, so the silhouette must be
// solid. render.mjs drives window.renderFrame(name, u); u is the loop phase 0-1.
import * as T from 'three';
import { RoomEnvironment } from 'three/addons/environments/RoomEnvironment.js';
import { createMascot,pose,moods,palette,orbRadii } from '../rig.js';
import { createFace } from './face.js';
import { emotes,plates } from './emotes.js';
import { createTape } from './tape.js';

const SIZE=768,scene=new T.Scene(),camera=new T.PerspectiveCamera(36,1,.1,100);
const renderer=new T.WebGLRenderer({antialias:true,preserveDrawingBuffer:true});
renderer.setPixelRatio(1);renderer.setSize(SIZE,SIZE);renderer.toneMapping=T.ACESFilmicToneMapping;renderer.toneMappingExposure=1.05;
document.body.append(renderer.domElement);
const pmrem=new T.PMREMGenerator(renderer);
scene.environment=pmrem.fromScene(new RoomEnvironment(),.04).texture;scene.environmentIntensity=.5;
scene.add(new T.HemisphereLight(0xe6eef5,0x5a6672,1.5));
// Shells must stay visible on Discord's near-black theme: brighter graphite,
// a broad key and rims from both sides instead of an outline.
for(const [color,power,pos] of [[0xf0f5ff,60,[2.5,5,5]],[0xdfeaff,70,[-5,2,-1.5]],[0xdfeaff,70,[5,2,-1.5]],[0xcfe0ff,26,[0,-4,3]]]){const l=new T.PointLight(color,power);l.position.set(...pos);scene.add(l);}

const model=createMascot();scene.add(model);
const get=name=>model.getObjectByName(name);
get('CrownArmor').material.color.set(0x435261);get('CrownArmor').material.metalness=.25;
// Seams are hairlines in the studio; at 128 px they need real width.
for(const plate of plates){const old=get(plate+'Seam_default').geometry,seam=new T.TubeGeometry(old.parameters.path,192,.026,8,true);
  for(const mood of moods){const m=get(plate+'Seam_'+mood);m.geometry=seam;m.material=new T.MeshBasicMaterial({color:new T.Color(palette[mood]).lerp(new T.Color(0xffffff),.25)});}}
for(const mood of moods){const m=get('Inner_'+mood).material;m.color.set(palette[mood]).lerp(new T.Color(0x556070),.25).multiplyScalar({happy:.34,default:.48}[mood]??.58);}
const casing=new T.Scene();casing.background=new T.Color(0x020405);
for(const [position,w,h,power] of [[[4,6,-3],5,4,48],[[-4,2,3],2,4,3]]){const panel=new T.Mesh(new T.PlaneGeometry(w,h),new T.MeshBasicMaterial({color:new T.Color(power,power,power),side:T.DoubleSide}));panel.position.set(...position);panel.lookAt(0,0,0);casing.add(panel);}
const casingMap=pmrem.fromScene(casing,.04).texture;

// One set of lights, recolored per mood (as in the studio viewer).
const lights=[];
for(const plate of plates){
  const light=get(plate+'Underlight_default').clone();
  light.traverse(s=>{if(s.isSpotLight)s.target=s.children.find(c=>c.name===s.name+'Target');});
  for(const mood of moods)get(plate+'Underlight_'+mood).removeFromParent();
  get('ArmorRig').add(light);light.traverse(s=>{if(s.isLight)s.userData.power=s.intensity;});lights.push([plate,light]);
}
for(const mood of moods){
  const material=get('Glass_'+mood).material;material.envMap=casingMap;material.envMapIntensity=.5;
  material.onBeforeCompile=shader=>{
    shader.uniforms.scatterTint={value:new T.Color(palette[mood])};shader.uniforms.orbRadii={value:new T.Vector2(orbRadii.outer,orbRadii.inner)};
    shader.fragmentShader='uniform vec3 scatterTint; uniform vec2 orbRadii;\n'+shader.fragmentShader
      .replace('#include <lights_fragment_end>','#include <lights_fragment_end>\nreflectedLight.directSpecular *= .04;')
      .replace('#include <opaque_fragment>',`
        float viewCosine=clamp(dot(normal,normalize(vViewPosition)),0.0,1.0);
        float edgeVolume=smoothstep(.25,.85,1.0-viewCosine);
        outgoingLight+=scatterTint*(.05+.50*edgeVolume);
        #include <opaque_fragment>`);
  };
  material.customProgramCacheKey=()=>'emoji-glass-'+mood;
}
// The reference's plates glow with the mood color on the inside. Bake that into
// the vertex colors, keyed on radius: inner surface 1.085, outer 1.235.
let tinted;
function tintShells(mood){
  if(tinted===mood)return;tinted=mood;
  const metal=get('CrownArmor').material.color,glow=new T.Color(palette[mood]).multiplyScalar(mood==='default'?.10:.45),v=new T.Vector3();
  for(const plate of plates){const {position,color}=get(plate+'Armor').geometry.attributes;
    for(let i=0;i<position.count;i++){const t=T.MathUtils.smoothstep(1.16-v.fromBufferAttribute(position,i).length(),.02,.065),mix=(a,b)=>.9*(1-t)+t*b/a;color.setXYZ(i,mix(metal.r,glow.r),mix(metal.g,glow.g),mix(metal.b,glow.b));}
    color.needsUpdate=true;}
}
const face=createFace();get('Body').add(face.group);
const tape=createTape();scene.add(tape.group);
const maskMaterial=new T.MeshBasicMaterial({color:0xffffff,toneMapped:false});

window.emotes=Object.fromEntries(Object.entries(emotes).map(([k,v])=>[k,{seconds:v.seconds,frames:v.frames}]));
window.renderFrame=(name,u)=>{
  const {mood,evaluate}=emotes[name];
  pose(model,mood,0);get('Face').visible=false;
  const state=evaluate(u);tintShells(mood);
  for(const m of moods){const on=m===mood;get('Orb_'+m).visible=on;for(const p of plates)get(p+'Trim_'+m).visible=on;}
  // Flying away shrinks the whole model; its own lights dim to match the distance.
  const {x,y,k:size}=state.flight??{x:0,y:0,k:1};
  model.visible=size>0;model.scale.setScalar(size||1);model.position.set(x,y,0);tape.update(state.tape);
  const orb=state.orb??1.34;get('Orb_'+mood).scale.setScalar(orb);face.group.scale.setScalar(orb);
  const body=get('Body');body.position.set(...(state.position??[0,0,0]));body.rotation.set(...(state.rotation??[0,0,0]));body.scale.set(...(state.scale??[1,1,1]));
  get('ArmorRig').rotation.set(0,0,state.orbit??0);
  for(const [plate,light] of lights){light.traverse(s=>{if(s.isLight){s.color.setHex(palette[mood]);s.intensity=s.userData.power*size*size;}});}
  // Smaller plates, set further out than the studio's, leave room for the face.
  for(const plate of plates){
    const p=get(plate),out=new T.Vector3().fromArray(p.userData.openDirection),k=.86;
    p.scale.setScalar(k);p.position.addScaledVector(out,1.16*(1-k)+.06);
    if(state.symmetric&&plate==='Chin')p.position.copy(out).multiplyScalar(.96*.44+1.16*(1-k)+.06);
    else if(plate==='Chin')p.position.add(new T.Vector3(-.20,-.26,-.16));
    if(plate==='Crown')p.position.add(new T.Vector3(-.03,.10,-.10));
    state.plates?.[plate]?.(p);
  }
  face.update(state.face,mood);
  const view=state.camera??[.9,.35,9];camera.position.set(...view);camera.lookAt(0,0,0);
  scene.background=new T.Color(palette[mood]).multiplyScalar(.35);scene.overrideMaterial=null;
  renderer.toneMapping=T.ACESFilmicToneMapping;renderer.render(scene,camera);
  const color=renderer.domElement.toDataURL('image/png');
  // Separate coverage pass, so nothing translucent can leak into the edge.
  scene.background=new T.Color(0);scene.overrideMaterial=maskMaterial;renderer.toneMapping=T.NoToneMapping;renderer.render(scene,camera);
  const mask=renderer.domElement.toDataURL('image/png');scene.overrideMaterial=null;
  return {color,mask};
};
window.stageReady=true;
