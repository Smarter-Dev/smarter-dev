// Emoji face: the studio's features (white eyes, black pupils, glints, curved
// strokes) redrawn larger and heavier so they survive 22 px. Everything is
// rebuilt per frame and projected onto the orb, like the rig's own face.
import * as T from 'three';
const R=.984;
const flat=(color,layer)=>{const m=new T.MeshBasicMaterial({color,toneMapped:false,side:T.DoubleSide});m.userData.layer=layer;return m;};
const materials={white:flat(0xf2ffff,1),ink:flat(0x02060a,2),glint:flat(0xffffff,3),tongue:flat(0xff6f91,3),tear:flat(0xbfeaff,4),tearEdge:flat(0x0b3f9c,3)};
function project(points,indices,material){
  const positions=[],r=R+material.userData.layer*.003;
  for(const [x,y] of points)positions.push(x,y,Math.sqrt(Math.max(.02,r*r-x*x-y*y)));
  const g=new T.BufferGeometry();g.setAttribute('position',new T.Float32BufferAttribute(positions,3));g.setIndex(indices);
  return new T.Mesh(g,material);
}
// Filled star-convex outline, with inner rings so the patch follows the sphere.
function blob(cx,cy,outline,material){
  const points=[[cx,cy]],indices=[],n=outline.length,rings=8;
  for(let j=1;j<=rings;j++)for(const [x,y] of outline)points.push([cx+(x-cx)*j/rings,cy+(y-cy)*j/rings]);
  for(let j=0;j<rings;j++)for(let i=0;i<n;i++){const a=1+(j-1)*n+i,b=1+(j-1)*n+(i+1)%n,c=1+j*n+i,d=1+j*n+(i+1)%n;if(!j)indices.push(0,c,d);else indices.push(a,c,d,a,d,b);}
  return project(points,indices,material);
}
const ellipse=(cx,cy,rx,ry)=>Array.from({length:48},(_,i)=>[cx+rx*Math.cos(i/24*Math.PI),cy+ry*Math.sin(i/24*Math.PI)]);
const disc=(cx,cy,rx,ry,material)=>blob(cx,cy,ellipse(cx,cy,rx,ry),material);
function stroke(points,width,material){
  const curve=new T.CatmullRomCurve3(points.map(([x,y])=>new T.Vector3(x,y,0))),out=[],indices=[],group=new T.Group();
  for(let i=0;i<=40;i++){const p=curve.getPoint(i/40),t=curve.getTangent(i/40);out.push([p.x-t.y*width,p.y+t.x*width],[p.x+t.y*width,p.y-t.x*width]);if(i<40){const a=i*2;indices.push(a,a+1,a+2,a+1,a+3,a+2);}}
  group.add(project(out,indices,material));
  for(const end of [0,1]){const p=curve.getPoint(end);group.add(disc(p.x,p.y,width,width,material));}
  return group;
}
const arc=(cx,cy,w,h)=>Array.from({length:17},(_,i)=>{const v=i/8-1;return [cx+v*w,cy+h*(1-v*v)];});
export function createFace(){
  const group=new T.Group();group.name='EmojiFace';
  return {group,update(f){
    group.traverse(n=>n.geometry?.dispose());group.clear();const add=o=>group.add(o);
    for(const side of [-1,1]){
      const eye={open:1,joy:0,gaze:[0,0],size:1,...f.eyes,...(side<0?f.left:f.right)},cx=side*.37,cy=.16;
      if(eye.joy)add(stroke(arc(cx,cy-.06,.20,.20*eye.joy),.055,materials.white));
      else if(eye.open<.16)add(stroke(arc(cx,cy,.21,-.05),.05,materials.white));
      else{
        const rx=.215*eye.size,ry=.30*eye.size*eye.open,[gx,gy]=eye.gaze;
        add(disc(cx,cy,rx,ry,materials.white));
        add(disc(cx+gx,cy+gy*eye.open,.135*eye.size,.215*eye.size*eye.open,materials.ink));
        add(disc(cx+gx+.045,cy+(gy+.09)*eye.open,.05*eye.size,.062*eye.size*eye.open,materials.glint));
      }
      if(f.brow){const [lift,slope]=f.brow;add(stroke([[cx-.19,cy+lift+slope*side],[cx,cy+lift+.02],[cx+.19,cy+lift-slope*side]],.045,materials.ink));}
    }
    const m=f.mouth,my=m.y??-.34;
    if(m.type==='curve')add(stroke(arc(m.x??0,my,m.width,m.bend),m.weight??.045,materials.white));
    if(m.type==='open'){
      const w=m.width,h=m.height,shape=s=>[...Array.from({length:17},(_,i)=>[(i/8-1)*w*s,my+.02*(s-1)]),...Array.from({length:23},(_,i)=>{const a=-(i+1)/24*Math.PI;return [w*s*Math.cos(a),my+h*s*Math.sin(a)];})];
      add(blob(0,my-h*.35,shape(1).map(([x,y])=>[x*1.0,y]),materials.ink));
      const o=shape(1);add(stroke([...o,o[0]],.032,materials.glint));
      add(disc(0,my-h*.68,w*.5,h*.24,materials.tongue));
    }
    if(f.tongue){const [x,y,w,h]=f.tongue;add(blob(x,y-h/2,Array.from({length:32},(_,i)=>{const a=i/16*Math.PI;return [x+w*Math.cos(a),y-h/2+h/2*Math.sign(Math.sin(a))*Math.abs(Math.sin(a))**.75];}),materials.tongue));}
    for(const [x,y,s] of f.tears??[]){const drop=k=>Array.from({length:40},(_,i)=>{const a=i/20*Math.PI;return [x+k*s*.62*Math.cos(a)*(1-.55*Math.max(0,Math.sin(a))),y+k*s*(Math.sin(a)>0?1.5:.75)*Math.sin(a)];});add(blob(x,y,drop(1.28),materials.tearEdge));add(blob(x,y,drop(1),materials.tear));}
  }};
}
