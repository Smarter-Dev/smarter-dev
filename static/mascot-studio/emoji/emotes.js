// Seven seamless loops, tuned for 22-48 px. evaluate(u) must be periodic in u.
import * as T from 'three';
import { flight,wrap } from './tape.js';
export const plates=['Crown','Chin','Side','RearCap'];
const TAU=Math.PI*2,sin=x=>Math.sin(x*TAU),cos=x=>Math.cos(x*TAU);
const smooth=(a,b,x)=>{const t=Math.min(1,Math.max(0,(x-a)/(b-a)));return t*t*t*(t*(t*6-15)+10);};
// 0 -> 1 -> 0 window with eased shoulders.
const window_=(u,a,b,c,d)=>smooth(a,b,u)-smooth(c,d,u);
const blink=(u,at,width=.045)=>1-.97*Math.exp(-(((u-at)/width)**4));
const out=p=>new T.Vector3().fromArray(p.userData.openDirection);
const push=amount=>p=>p.position.addScaledVector(out(p),amount);
const twist=angle=>p=>p.quaternion.multiply(new T.Quaternion().setFromAxisAngle(out(p),angle));
const every=fn=>Object.fromEntries(plates.map(name=>[name,fn]));

export const emotes={
  wave:{mood:'default',seconds:1.2,frames:24,evaluate(u){
    // The side plate lifts off the shell and becomes a hand: it is hinged at
    // its lower tip and swings twice per loop.
    const swing=sin(u*2);
    return {position:[-.72-.03*swing,.03*cos(u*2),0],rotation:[0,.05,.07-.035*swing],
      plates:{Side(p){
        // Its lit inner side faces the viewer, like a palm.
        const palm=new T.Vector3(.30,0,-.95).normalize(),axis=new T.Vector3(0,0,1),angle=-.40+.54*swing,k=.74;
        p.scale.setScalar(k);
        p.quaternion.setFromAxisAngle(axis,angle).multiply(new T.Quaternion().setFromUnitVectors(out(p),palm));
        p.position.set(1.62-Math.sin(angle)*.85,-.30+Math.cos(angle)*.85,.62).sub(palm.multiplyScalar(1.16*k).applyAxisAngle(axis,angle));
      }},
      face:{eyes:{open:blink(u,.75,.05),gaze:[.03,.0]},mouth:{type:'open',width:.23,height:.24,y:-.27}}};
  }},
  happy:{mood:'happy',seconds:1.2,frames:24,evaluate(u){
    const hop=Math.abs(sin(u)),squash=(1-hop)**4;
    return {position:[.10*sin(u),.42*hop-.1*squash,0],rotation:[0,.10*sin(u),-.17*sin(u)],scale:[1+.07*squash,1-.09*squash,1+.07*squash],
      plates:every(push(.10*hop)),face:{eyes:{joy:1.15},mouth:{type:'open',width:.30,height:.30,y:-.24}}};
  }},
  excited:{mood:'excited',seconds:1.6,frames:32,evaluate(u){
    const jump=Math.abs(sin(u*1.5+0)),hop=(1-cos(u*4))/2;
    return {position:[.04*sin(u*4+.25),.30*hop,0],rotation:[-.05,0,.07*sin(u*2)],orbit:TAU*smooth(.08,.92,u),symmetric:true,
      plates:every(push(.12+.08*hop)),face:{eyes:{size:1.14+.08*hop},mouth:{type:'open',width:.27,height:.36,y:-.25}}};
  }},
  playful:{mood:'playful',seconds:1.8,frames:36,evaluate(u){
    const wink=window_(u,.20,.29,.60,.69),wobble=sin(u);
    return {position:[.05*wobble,.05*wink,0],rotation:[0,.12*wobble,-.20*wink+.12*(1-wink)],orbit:.16*sin(u-.1),
      plates:Object.fromEntries(plates.map((n,i)=>[n,push(.05+.10*sin(u+i*.25))])),
      face:{left:{size:1.08,gaze:[.04,0]},right:{open:1-wink,gaze:[.04,0]},mouth:{type:'curve',width:.25,bend:-.16,y:-.24,weight:.045},tongue:wink>.05?[.10,-.36,.10,.24*wink]:null}};
  }},
  working:{mood:'working',seconds:1.8,frames:36,evaluate(u){
    const scan=cos(u);
    return {position:[0,.02*sin(u*2),0],rotation:[.10,.10*scan,0],
      plates:every(twist(TAU*2*u)),face:{eyes:{gaze:[-.085*scan,-.085],open:.86},brow:[.37,-.012],mouth:{type:'curve',width:.13,bend:0,y:-.36}}};
  }},
  sad:{mood:'sad',seconds:2.4,frames:40,evaluate(u){
    const sigh=(1-cos(u))/2,fall=smooth(.15,.80,u);
    return {position:[0,-.12*sigh,0],rotation:[.16+.05*sigh,-.05,-.06-.05*sigh],
      plates:Object.fromEntries(plates.map(n=>[n,p=>{p.position.y-=.10*sigh;push(-.03)(p);}])),
      face:{eyes:{gaze:[0,-.07],open:.90-.12*sigh},brow:[.36,.09],mouth:{type:'curve',width:.20,bend:.14,y:-.46},tears:u>.1&&u<.9?[[.40,-.10-.42*fall,.15*window_(u,.10,.25,.78,.90)]]:null}};
  }},
  fly:{mood:'default',seconds:2,frames:40,evaluate(u){
    // Qubit cruises with the tape streaming behind, winds up, shoots off to a
    // vanishing point, then pops back out of the dust.
    const t=wrap(u),dash=smooth(.25,.36,t),windup=smooth(.14,.25,t)*(1-dash),bob=sin(u*3);
    return {camera:[0,0,11.6],flight:flight(t),tape:t,
      position:[0,.05*bob*(1-dash),0],rotation:[-.10,.12,-.24-.12*dash+.12*windup+.03*bob],scale:[1+.10*windup,1-.10*windup,1],
      plates:every(push(.03+.03*bob-.05*windup)),
      face:{eyes:{gaze:[.05,.04],size:1.06},mouth:{type:'open',width:.25,height:.31,y:-.25}}};
  }},
};
