'use strict';

function createAvatarPreview(canvas) {
  const gl = canvas.getContext('webgl2', {alpha:true, antialias:true, preserveDrawingBuffer:true});
  if (!gl) throw new Error('当前浏览器无法启用 WebGL 2 预览');
  function shader(type, source) {
    const result = gl.createShader(type);
    gl.shaderSource(result, source);
    gl.compileShader(result);
    if (!gl.getShaderParameter(result, gl.COMPILE_STATUS)) throw new Error(gl.getShaderInfoLog(result));
    return result;
  }
  const vertex = shader(gl.VERTEX_SHADER, `#version 300 es
    layout(location=0) in vec3 position;
    layout(location=1) in vec2 uv;
    uniform vec3 center;
    uniform vec2 orbit;
    uniform vec2 framing;
    out vec2 texcoord;
    out vec3 viewPosition;
    void main(){
      vec3 p=position-center;
      float yc=cos(orbit.x), ys=sin(orbit.x);
      float pc=cos(orbit.y), ps=sin(orbit.y);
      p=vec3(p.x*yc-p.z*ys,p.y,p.x*ys+p.z*yc);
      p=vec3(p.x,p.y*pc-p.z*ps,p.y*ps+p.z*pc);
      viewPosition=p;
      gl_Position=vec4(p.x*framing.x,p.y*framing.y,p.z*framing.y*0.2,1.);
      texcoord=uv;
    }
  `);
  const fragment = shader(gl.FRAGMENT_SHADER, `#version 300 es
    precision highp float;
    uniform sampler2D colorMap;
    in vec2 texcoord;
    in vec3 viewPosition;
    out vec4 color;
    void main(){
      vec4 texel=texture(colorMap,texcoord);
      if(texel.a<0.08)discard;
      vec3 n=normalize(cross(dFdx(viewPosition),dFdy(viewPosition)));
      float light=0.68+0.32*abs(dot(n,normalize(vec3(.25,.6,1.))));
      color=vec4(texel.rgb*light,texel.a);
    }
  `);
  const program = gl.createProgram();
  gl.attachShader(program, vertex);
  gl.attachShader(program, fragment);
  gl.linkProgram(program);
  gl.deleteShader(vertex);
  gl.deleteShader(fragment);
  if (!gl.getProgramParameter(program, gl.LINK_STATUS)) throw new Error(gl.getProgramInfoLog(program));
  const centerUniform = gl.getUniformLocation(program, 'center');
  const orbitUniform = gl.getUniformLocation(program, 'orbit');
  const framingUniform = gl.getUniformLocation(program, 'framing');
  let meshes = [], nodes = [], textures = new Map(), stamp = 0;
  let center = [0,0,0], radius = 1, yaw = Math.PI, pitch = .12, zoom = 1, duration = 1, position = 0;

  function multiply(out, left, right) {
    for (let c=0;c<4;c++) {
      for (let r=0;r<4;r++) {
        let value = 0;
        for (let k=0;k<4;k++) value += left[k*4+r]*right[c*4+k];
        out[c*4+r] = value;
      }
    }
  }

  function transform(out, pose) {
    const [[px,py,pz],[x,y,z,w],[sx,sy,sz]] = pose;
    out.set([
      (1-2*(y*y+z*z))*sx, 2*(x*y+w*z)*sx, 2*(x*z-w*y)*sx, 0,
      2*(x*y-w*z)*sy, (1-2*(x*x+z*z))*sy, 2*(y*z+w*x)*sy, 0,
      2*(x*z+w*y)*sz, 2*(y*z-w*x)*sz, (1-2*(x*x+y*y))*sz, 0, px,py,pz,1
    ]);
  }

  function decode(encoded, Type) {
    return new Type(Uint8Array.from(atob(encoded), char=>char.charCodeAt(0)).buffer);
  }

  function makeTexture(source, revision) {
    const texture = gl.createTexture();
    gl.bindTexture(gl.TEXTURE_2D, texture);
    gl.texImage2D(gl.TEXTURE_2D,0,gl.RGBA,1,1,0,gl.RGBA,gl.UNSIGNED_BYTE,new Uint8Array([185,190,200,255]));
    gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MIN_FILTER,gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_MAG_FILTER,gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_S,gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D,gl.TEXTURE_WRAP_T,gl.CLAMP_TO_EDGE);
    const image = new Image();
    image.onload = () => {
      if (revision !== stamp) return;
      gl.bindTexture(gl.TEXTURE_2D, texture);
      gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL,true);
      gl.texImage2D(gl.TEXTURE_2D,0,gl.RGBA,gl.RGBA,gl.UNSIGNED_BYTE,image);
      draw(position);
    };
    image.src = source;
    return texture;
  }

  function meshBuffer(data) {
    const vertices = decode(data.vertices, Float32Array);
    const indices = decode(data.indices, Uint16Array);
    const buffer = gl.createBuffer(), index = gl.createBuffer(), vao = gl.createVertexArray();
    gl.bindVertexArray(vao);
    gl.bindBuffer(gl.ARRAY_BUFFER, buffer);
    gl.bufferData(gl.ARRAY_BUFFER, vertices, gl.DYNAMIC_DRAW);
    gl.enableVertexAttribArray(0);
    gl.vertexAttribPointer(0,3,gl.FLOAT,false,32,0);
    gl.enableVertexAttribArray(1);
    gl.vertexAttribPointer(1,2,gl.FLOAT,false,32,24);
    gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, index);
    gl.bufferData(gl.ELEMENT_ARRAY_BUFFER, indices, gl.STATIC_DRAW);
    return {...data, buffer, index, vao, vertices, posed:new Float32Array(vertices),
      weights:decode(data.weights,Float32Array), joints:decode(data.joints,Uint16Array),
      transforms:data.bones.map(()=>new Float32Array(16))};
  }

  function poseMeshes(time) {
    for (const node of nodes) {
      const frames = node.frames || [];
      const index = Math.max(0, Math.min(frames.length-1,Math.round(time/duration*(frames.length-1))));
      transform(node.local, frames[index] || node.rest);
      if (node.parent < 0) node.world.set(node.local);
      else multiply(node.world,nodes[node.parent].world,node.local);
    }
    for (const mesh of meshes) {
      mesh.bones.forEach((bone,i)=>multiply(mesh.transforms[i],nodes[bone].world,mesh.bind[i]));
      for (let offset=0, joint=0;offset<mesh.vertices.length;offset+=8,joint+=4) {
        const x=mesh.vertices[offset], y=mesh.vertices[offset+1], z=mesh.vertices[offset+2];
        let px=0,py=0,pz=0;
        const count=mesh.bones.length ? 4 : 1;
        for (let i=0;i<count;i++) {
          const weight=mesh.bones.length ? mesh.weights[joint+i] : 1;
          if (!weight) continue;
          const m=mesh.bones.length ? mesh.transforms[mesh.joints[joint+i]] : nodes[mesh.node].world;
          px += weight*(m[0]*x+m[4]*y+m[8]*z+m[12]);
          py += weight*(m[1]*x+m[5]*y+m[9]*z+m[13]);
          pz += weight*(m[2]*x+m[6]*y+m[10]*z+m[14]);
        }
        mesh.posed[offset]=px; mesh.posed[offset+1]=py; mesh.posed[offset+2]=pz;
      }
    }
  }

  function draw(time) {
    position=time;
    const ratio=Math.min(devicePixelRatio||1,2);
    const width=Math.max(1,Math.round(canvas.clientWidth*ratio));
    const height=Math.max(1,Math.round(canvas.clientHeight*ratio));
    if(canvas.width!==width||canvas.height!==height){canvas.width=width;canvas.height=height}
    gl.viewport(0,0,width,height);
    gl.clearColor(0,0,0,0);
    gl.clear(gl.COLOR_BUFFER_BIT|gl.DEPTH_BUFFER_BIT);
    if(!meshes.length)return;
    poseMeshes(time);
    gl.useProgram(program);
    gl.enable(gl.DEPTH_TEST);
    gl.enable(gl.BLEND);
    gl.blendFuncSeparate(gl.SRC_ALPHA,gl.ONE_MINUS_SRC_ALPHA,gl.ONE,gl.ONE_MINUS_SRC_ALPHA);
    const fit=zoom/radius;
    gl.uniform3fv(centerUniform,center);
    gl.uniform2f(orbitUniform,yaw,pitch);
    gl.uniform2f(framingUniform,fit*Math.min(height/width,1),fit*Math.min(width/height,1));
    for(const mesh of meshes){
      gl.bindVertexArray(mesh.vao);
      gl.bindBuffer(gl.ARRAY_BUFFER,mesh.buffer);
      gl.bufferSubData(gl.ARRAY_BUFFER,0,mesh.posed);
      for(const part of mesh.parts){
        gl.bindTexture(gl.TEXTURE_2D,textures.get(part.name));
        gl.drawElements(gl.TRIANGLES,part.count,gl.UNSIGNED_SHORT,part.offset);
      }
    }
  }

  function setScene(scene, keepFraming=false) {
    stamp++;
    for(const mesh of meshes){
      gl.deleteVertexArray(mesh.vao);gl.deleteBuffer(mesh.buffer);gl.deleteBuffer(mesh.index);
    }
    for(const texture of textures.values())gl.deleteTexture(texture);
    meshes = scene.meshes.map(meshBuffer);
    nodes = scene.nodes.map(node=>({...node,world:new Float32Array(16),local:new Float32Array(16)}));
    textures = new Map(Object.entries(scene.textures).map(([name,source])=>[name,makeTexture(source,stamp)]));
    duration = scene.duration || 1;
    poseMeshes(0);
    const minimum=[Infinity,Infinity,Infinity], maximum=[-Infinity,-Infinity,-Infinity];
    for(const mesh of meshes){
      for(let i=0;i<mesh.posed.length;i+=8){
        for(let d=0;d<3;d++){
          minimum[d]=Math.min(minimum[d],mesh.posed[i+d]);
          maximum[d]=Math.max(maximum[d],mesh.posed[i+d]);
        }
      }
    }
    if(meshes.length&&!keepFraming){
      center=minimum.map((value,i)=>(value+maximum[i])/2);
      radius=Math.max(.001,Math.hypot(...maximum.map((value,i)=>value-minimum[i]))*.58);
    }
    draw(0);
  }

  let pointer=null;
  canvas.addEventListener('pointerdown',event=>{
    pointer=[event.clientX,event.clientY];
    canvas.setPointerCapture(event.pointerId);
  });
  canvas.addEventListener('pointermove',event=>{
    if(!pointer)return;
    yaw+=(event.clientX-pointer[0])*.012;
    pitch=Math.max(-1.3,Math.min(1.3,pitch+(event.clientY-pointer[1])*.012));
    pointer=[event.clientX,event.clientY];
    draw(position);
  });
  canvas.addEventListener('lostpointercapture',()=>{pointer=null});
  canvas.addEventListener('wheel',event=>{
    event.preventDefault();
    zoom=Math.max(.3,Math.min(5,zoom*Math.exp(-event.deltaY*.001)));
    draw(position);
  },{passive:false});
  new ResizeObserver(()=>draw(position)).observe(canvas);
  return {
    setScene, draw,
    view(battle){yaw=battle?Math.PI*1.25:Math.PI;pitch=battle ? .35 : .08;zoom=1;draw(position)},
    clear(){setScene({duration:1,meshes:[],nodes:[],textures:{}})},
    capture(){
      draw(position);
      const copy=document.createElement('canvas');
      copy.width=canvas.width;
      copy.height=canvas.height;
      const context=copy.getContext('2d');
      context.drawImage(canvas,0,0);
      const image=context.getImageData(0,0,copy.width,copy.height);
      let left=copy.width,top=copy.height,right=-1,bottom=-1;
      for(let y=0;y<copy.height;y++){
        for(let x=0;x<copy.width;x++){
          if(image.data[(y*copy.width+x)*4+3]<8)continue;
          left=Math.min(left,x);top=Math.min(top,y);right=Math.max(right,x);bottom=Math.max(bottom,y);
        }
      }
      if(right<left)throw new Error('当前画面没有可用的角色图');
      const result=document.createElement('canvas');
      result.width=right-left+1;
      result.height=bottom-top+1;
      result.getContext('2d').putImageData(image,-left,-top);
      return result.toDataURL('image/png');
    }
  };
}
