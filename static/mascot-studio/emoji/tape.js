// Qubit's flight path and the Turing-machine tape it leaves behind (qubit_fly).
// Distances w run along the path, in world units, relative to Qubit's cruising
// spot. Past it the path recedes to a vanishing point; behind it, it stays flat.
import * as T from 'three';
const DEPTH=1.8,EYE=11.6,CELL=1.62,TALL=1.85,BITS=[1,0,1,1,0,0,1,0],SPEED=3.7*CELL;
const HOME=[1.35,1.0],DIRECTION=[.80,.60],VANISH=1.7,START=-2.9,CRUISE=.8;
const smooth=(a,b,x)=>{const t=Math.min(1,Math.max(0,(x-a)/(b-a)));return t*t*(3-2*t);};
const hash=n=>{const x=Math.sin(n*127.1+311.7)*43758.5453;return x-Math.floor(x);};
// t is one flight's own clock: cruise at 0, gone by .5, back from -.42.
export const wrap=u=>u<.5?u:u-1;
const along=t=>{
  const enter=1-smooth(-.42,-.2,t),dash=Math.max(0,(t-.27)/.22);
  return START*enter-.42*smooth(.14,.25,t)*(1-smooth(.25,.32,t))+22*dash**3+1.2*dash;
};
const scaleAt=w=>w>0?VANISH/(VANISH+w):1;
export function place(w){const p=w>0?VANISH*w/(VANISH+w):w;return [HOME[0]+DIRECTION[0]*p,HOME[1]+DIRECTION[1]*p];}
export function flight(t){
  const w=along(t),k=CRUISE*scaleAt(w)*smooth(-.45,-.27,t),[x,y]=place(w);
  return {x,y,k:t>.5||k<.06?0:k,w};
}
function cellTexture(bit){
  const c=document.createElement('canvas');c.width=c.height=256;const g=c.getContext('2d');
  g.fillStyle='#14202c';g.fillRect(0,0,256,256);g.fillStyle='#ffe9a8';g.fillRect(20,24,216,208);
  g.strokeStyle='#14202c';g.lineWidth=36;g.lineCap='butt';g.lineJoin='miter';g.beginPath();
  if(bit){g.moveTo(88,88);g.lineTo(134,66);g.lineTo(134,206);}else g.ellipse(128,128,46,62,0,0,7);
  g.stroke();
  const t=new T.CanvasTexture(c);t.colorSpace=T.SRGBColorSpace;t.anisotropy=8;return t;
}
export function createTape(){
  const group=new T.Group();group.name='Tape';
  // Behind Qubit, scaled up so that it lines up with the z=0 plane on screen.
  group.position.z=-DEPTH;group.scale.setScalar((EYE+DEPTH)/EYE);
  const cells=[0,1].map(b=>new T.MeshBasicMaterial({map:cellTexture(b),toneMapped:false,side:T.DoubleSide}));
  const gold=new T.MeshBasicMaterial({color:0xffc233,toneMapped:false});
  const mesh=(points,uvs,indices,material)=>{const g=new T.BufferGeometry();g.setAttribute('position',new T.Float32BufferAttribute(points.flat(),3));if(uvs)g.setAttribute('uv',new T.Float32BufferAttribute(uvs.flat(),2));g.setIndex(indices);group.add(new T.Mesh(g,material));};
  // The ribbon's cross direction stays upright, so digits are not tilted.
  const point=(w,v,t)=>{const [x,y]=place(w),k=scaleAt(w),ripple=.10*Math.sin(w*1.5+t*Math.PI*4)*smooth(0,-1.2,w);return [x-.10*v*k,y+ripple+TALL*v*k];};
  function trail(t){
    const head=along(t),drift=SPEED*t,start=START-.42*SPEED;
    // Crumbling starts at the tail; once Qubit is gone it sweeps up the tape.
    const front=-3.9+5*smooth(.42,.60,t)+40*smooth(.52,.66,t)**2;
    for(let i=Math.floor(start/CELL);i<40;i++){
      const w0=i*CELL-drift,w1=w0+CELL;
      if(w0<-6||w0>head||i*CELL<start||scaleAt(w0)<.1)continue;
      const bit=cells[BITS[(i%8+8)%8]],loose=(front-w0)/1.5;
      if(loose<=0){
        const end=Math.min(w1,head),points=[],uvs=[],indices=[];
        for(let j=0;j<=10;j++){const f=j/10,w=w0+(end-w0)*f;for(const v of [-.5,.5]){points.push([...point(w,v,t),0]);uvs.push([(w-w0)/CELL,v+.5]);}if(j<10)indices.push(2*j,2*j+2,2*j+1,2*j+1,2*j+2,2*j+3);}
        mesh(points,uvs,indices,bit);continue;
      }
      const n=4;
      for(let a=0;a<n;a++)for(let b=0;b<n;b++){
        const seed=(i+40)*16+a*n+b,age=Math.max(0,loose-.45*(a/n)-.25*hash(seed)),size=1-age/.75;
        if(size<=.12||w0+(a+.5)*CELL/n>head)continue;
        const w=w0+(a+.5)*CELL/n,k=scaleAt(w),[cx,cy]=point(w,(b+.5)/n-.5,t),e=Math.min(1,age*1.6);
        const x=cx+e*k*(hash(seed+.3)-.35)*.7,y=cy+e*k*((b+.5)/n-.5+hash(seed+.6)*.5-.25)*1.0,turn=e*(hash(seed+.8)-.5)*3,c=Math.cos(turn),s=Math.sin(turn);
        const hw=CELL/n/2*k*size,hh=TALL/n/2*k*size,points=[],uvs=[];
        for(const [q,r] of [[-1,-1],[1,-1],[1,1],[-1,1]]){points.push([x+q*hw*c-r*hh*s,y+q*hw*s+r*hh*c,.01]);uvs.push([(a+(q+1)/2)/n,(b+(r+1)/2)/n]);}
        mesh(points,uvs,[0,1,2,0,2,3],bit);
      }
    }
  }
  function twinkle(t){
    const size=.62*smooth(.44,.50,t)*(1-smooth(.52,.62,t));if(size<.05)return;
    const [x,y]=place(40),points=[[x,y,.02]],indices=[],n=8;
    for(let i=0;i<n;i++){const r=size*(i%2?.26:1),a=i/n*Math.PI*2+t*2;points.push([x+r*Math.cos(a),y+r*Math.sin(a),.02]);indices.push(0,1+i,1+(i+1)%n);}
    mesh(points,null,indices,gold);
  }
  return {group,update(t){
    group.traverse(o=>o.geometry?.dispose());group.clear();
    if(t==null)return;
    for(const clock of [t,t+1]){trail(clock);twinkle(clock);}
  }};
}
