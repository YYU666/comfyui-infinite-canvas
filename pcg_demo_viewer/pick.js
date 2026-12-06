// Bounded CPU picking against the verified, already decoded scene. All geometry
// (including noneditable parts) occludes hits; a hit never infers its provenance.
const sub=(a,b)=>a.map((v,i)=>v-b[i]);
const dot=(a,b)=>a.reduce((sum,v,i)=>sum+v*b[i],0);
const cross=(a,b)=>[a[1]*b[2]-a[2]*b[1],a[2]*b[0]-a[0]*b[2],a[0]*b[1]-a[1]*b[0]];
const unit=a=>{const n=Math.hypot(...a);return n?a.map(v=>v/n):null;};
function vertex(positions,i,m){
  const [x,y,z]=positions.subarray(i*3,i*3+3);
  return [m[0]*x+m[4]*y+m[8]*z+m[12],m[1]*x+m[5]*y+m[9]*z+m[13],m[2]*x+m[6]*y+m[10]*z+m[14]];
}
function distance(origin,ray,a,b,c){
  const ab=sub(b,a),ac=sub(c,a),p=cross(ray,ac),det=dot(ab,p);
  if(Math.abs(det)<1e-12)return Infinity;
  const shift=sub(origin,a),u=dot(shift,p)/det;
  if(u<0||u>1)return Infinity;
  const q=cross(shift,ab),v=dot(ray,q)/det;
  if(v<0||u+v>1)return Infinity;
  const t=dot(ac,q)/det;return t>0?t:Infinity;
}
export function pickScenePart(scene,camera,x,y){
  if(!camera||!scene||!(x>=0&&x<=1&&y>=0&&y<=1)
    ||scene.instances.length>24||scene.metrics.triangleCount>4096||scene.metrics.pointCount)return null;
  const {eye,center,aspect,fovDegrees}=camera;
  const forward=unit(sub(center,eye)),right=forward&&unit(cross(forward,[0,1,0]));
  if(!right)return null;
  const up=cross(right,forward),half=Math.tan(fovDegrees*Math.PI/360);
  const ray=unit(forward.map((v,i)=>v+right[i]*(2*x-1)*half*aspect+up[i]*(1-2*y)*half));
  let nearest=Infinity, name=null;
  for(const instance of scene.instances){
    for(const p of scene.meshes[instance.mesh].primitives){
      if(p.mode!==4)continue;
      const n=p.indices?.length??p.vertexCount, at=i=>vertex(p.positions,p.indices?.[i]??i,instance.worldMatrix);
      for(let i=0;i<n;i+=3){
        const t=distance(eye,ray,at(i),at(i+1),at(i+2));
        if(t<nearest){nearest=t;name=instance.name;}
      }
    }
  }
  return name;
}
