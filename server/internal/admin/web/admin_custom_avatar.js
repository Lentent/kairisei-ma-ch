'use strict';

const avatarStudio = {
  draft:null, viewer:null, scene:null, busy:false, dirty:false, playing:false,
  time:0, tick:0, battle:false, wired:false
};
const avatarInput = name => document.getElementById('avatar-'+name);
const avatarAnchors = {
  skin_root:'模型根骨骼', chr_root:'根部特效', Spine1:'上身', chr_Spine:'上身特效',
  chr_Pelvis:'骨盆', chr_L_weapon_trans:'左手武器', s_050:'右手武器'
};
const avatarNumeric = {
  scale:'scale',height:'height',yaw:'yaw','weapon-roll':'weapon_roll'
};

function avatarOption(value, label) {
  return new Option(label,value);
}

function avatarLabel(text, element) {
  const label=document.createElement('label');
  label.append(text,element);
  return label;
}

async function avatarRequest(path, method='GET', body=null) {
  const headers = {};
  if (method!=='GET') {
    headers['X-Kairisei-Admin-Action']='apply';
    headers['Content-Type']=path==='/import' ? 'application/zip' : 'application/json';
    if (avatarStudio.draft?.id) {
      headers['X-Avatar-Draft']=avatarStudio.draft.id;
      headers['X-Avatar-Revision']=avatarStudio.draft.revision;
    }
  }
  const response=await fetch('/api/custom-avatar'+path,{method,headers,body,
    cache:'no-store',credentials:'same-origin'});
  if (!response.ok) {
    const error=await response.json().catch(()=>({error:'后台请求失败（'+response.status+'）'}));
    throw new Error(error.error||'后台请求失败');
  }
  return path==='/export' ? response.blob() : response.json();
}

function avatarMessage(text) {
  avatarInput('message').textContent=text;
  avatarInput('export-status').textContent=text;
}

async function avatarJob(operation) {
  if(avatarStudio.busy)return;
  avatarStudio.busy=true;
  const controls=[...document.querySelectorAll('#custom-avatar button,#custom-avatar input,#custom-avatar select')];
  const disabled=new Set(controls.filter(control=>control.disabled));
  controls.forEach(control=>{control.disabled=true});
  try {
    await operation();
  } catch(error) {
    avatarMessage(error.message);
  } finally {
    avatarStudio.busy=false;
    controls.forEach(control=>{control.disabled=disabled.has(control)});
  }
}

// Store the selected FBX and PNG files in the worker's ZIP layout without
// requiring an archive utility or recompressing the source images.
async function avatarInputArchive() {
  const source=avatarInput('zip').files[0];
  if(source)return source;
  const model=avatarInput('model').files[0];
  if(!model)throw new Error('请选择模型 FBX 或素材 ZIP');
  const input=[['model.fbx',model]];
  const weapon=avatarInput('weapon').files[0];
  if(weapon)input.push(['weapon.fbx',weapon]);
  for(const file of avatarInput('textures').files)input.push(['textures/'+file.name,file]);
  for(const file of avatarInput('animations').files)input.push(['animations/'+file.name,file]);
  if(input.length>256 || input.reduce((size,[,file])=>size+file.size,0)>95*1024*1024){
    throw new Error('请选择不超过 95 MB、最多 256 项的素材');
  }
  const local=[],central=[],names=new Set(),encoder=new TextEncoder();
  const table=Uint32Array.from({length:256},(_,i)=>{
    for(let bit=0;bit<8;bit++)i=(i>>>1)^((i&1)?0xedb88320:0);
    return i;
  });
  let offset=0, directorySize=0;
  for(const [name,file] of input){
    if(names.has(name.toLowerCase()))throw new Error('素材名称重复：'+name);
    names.add(name.toLowerCase());
    const label=encoder.encode(name), data=new Uint8Array(await file.arrayBuffer());
    let crc=0xffffffff;
    for(const byte of data)crc=(crc>>>8)^table[(crc^byte)&255];
    crc^=0xffffffff;
    const entry=new Uint8Array(30+label.length), index=new Uint8Array(46+label.length);
    const e=new DataView(entry.buffer), c=new DataView(index.buffer);
    e.setUint32(0,0x04034b50,true);e.setUint16(4,20,true);e.setUint16(6,0x800,true);
    e.setUint16(12,0x21,true);e.setUint32(14,crc,true);e.setUint32(18,data.length,true);
    e.setUint32(22,data.length,true);e.setUint16(26,label.length,true);entry.set(label,30);
    c.setUint32(0,0x02014b50,true);c.setUint16(4,20,true);c.setUint16(6,20,true);
    index.set(entry.subarray(6,28),8);
    c.setUint32(42,offset,true);index.set(label,46);
    local.push(entry,data);central.push(index);
    offset+=entry.length+data.length;directorySize+=index.length;
  }
  const end=new DataView(new ArrayBuffer(22));
  end.setUint32(0,0x06054b50,true);end.setUint16(8,input.length,true);end.setUint16(10,input.length,true);
  end.setUint32(12,directorySize,true);end.setUint32(16,offset,true);
  return new Blob([...local,...central,end.buffer],{type:'application/zip'});
}

function avatarEventList() {
  const events=avatarStudio.draft?.analysis?.events[avatarInput('event').value]||[];
  const duration=avatarStudio.scene?.duration||1;
  const markers=avatarInput('markers'), list=avatarInput('event-list');
  const entries=[], positions=[];
  for(const event of events){
    const label=event.time.toFixed(3)+' 秒 · '+event.name+(event.value?' · '+event.value:'')+
      (event.parameter?' · '+event.parameter:'');
    const row=document.createElement('li');
    const jump=document.createElement('button');
    jump.className='secondary';jump.type='button';jump.textContent=label;
    jump.addEventListener('click',()=>{avatarStop();avatarSeek(event.time)});
    row.append(jump);entries.push(row);
    if(event.time>=0&&event.time<=duration){
      const marker=document.createElement('i');
      marker.style.left=(event.time/duration*100)+'%';
      positions.push(marker);
    }else if(avatarStudio.scene){
      row.title='超出当前动作时长';
      row.className='avatar-event-outside';
    }
  }
  list.replaceChildren(...entries);
  markers.replaceChildren(...positions);
}

function avatarChangeMotion() {
  const motion=avatarInput('play-motion').value;
  const name=motion.replace(/^mot_/,'event_');
  if(avatarStudio.draft?.analysis?.events[name])avatarInput('event').value=name;
  else avatarInput('event').value='';
  avatarEventList();
}

function avatarCount() {
  const motions=avatarStudio.draft.options.motions;
  const slots=Object.values(motions);
  avatarInput('motion-count').textContent=slots.filter(Boolean).length+' / '+slots.length+' 已绑定';
}

function avatarRenderArt() {
  const {analysis,options}=avatarStudio.draft;
  const panels=[];
  for(const [kind,title] of [['portrait','2D 状态角色图'],['deck','卡组编辑头像']]){
    const section=document.createElement('div');
    const heading=document.createElement('h3');heading.textContent=title;
    const choose=document.createElement('input');choose.type='file';choose.accept='image/png';
    choose.addEventListener('change',()=>{
      const file=choose.files[0];
      if(!file)return;
      if(file.size>4*1024*1024||file.type!=='image/png'){avatarMessage('请选择 4 MB 以内的 PNG');return}
      const reader=new FileReader();
      reader.onload=()=>avatarSetArt(kind,String(reader.result));
      reader.onerror=()=>avatarMessage('读取 PNG 失败');
      reader.readAsDataURL(file);
    });
    const crop=document.createElement('select');
    crop.append(avatarOption('contain','完整显示'),avatarOption('cover','填满并居中裁切'));
    crop.value=options.crop[kind];
    crop.addEventListener('change',()=>{
      if(avatarStudio.scene)avatarStudio.scene.art={};
      options.crop[kind]=crop.value;avatarStudio.dirty=true;avatarRenderArt();
    });
    const capture=document.createElement('button');
    capture.className='secondary';capture.type='button';capture.textContent='使用当前 3D 画面';
    capture.addEventListener('click',()=>avatarJob(async()=>{
      if(!avatarStudio.scene){avatarMessage('请先生成 3D 预览');return}
      const image=avatarStudio.viewer.capture();
      if(image.length>5.5*1024*1024){avatarMessage('当前画面太大，请缩小预览窗口后再截图');return}
      avatarSetArt(kind,image);
    }));
    const figures=document.createElement('div');figures.className='avatar-art-variants';
    const assets=analysis.images.filter(asset=>asset.kind===kind);
    for(const asset of assets){
      const figure=document.createElement('figure'), frame=document.createElement('div'), caption=document.createElement('figcaption');
      frame.className='avatar-art-frame';
      frame.style.aspectRatio=asset.width+'/'+asset.height;
      const url=options.art?.[kind];
      if(url){
        const picture=document.createElement('img');picture.alt=title;
        picture.src=avatarStudio.scene?.art?.[asset.name]||url;
        picture.style.objectFit=options.crop[kind];
        frame.append(picture);
      }
      caption.textContent=asset.width+' × '+asset.height;
      caption.title=asset.name;
      figure.append(frame,caption);figures.append(figure);
    }
    const reference=document.createElement('details');
    const referenceTitle=document.createElement('summary');referenceTitle.textContent='原版图片对照';
    reference.append(referenceTitle);
    const sample=assets.find(asset=>asset.reference);
    if(sample){
      const picture=document.createElement('img');picture.src=sample.reference;picture.alt='原版'+title;
      picture.width=192;
      reference.append(picture);
    }else reference.hidden=true;
    section.append(heading,avatarLabel('透明 PNG',choose),avatarLabel('裁切',crop),capture,figures,reference);
    panels.push(section);
  }
  avatarInput('portraits').replaceChildren(...panels);
}

function avatarSetArt(kind,image) {
  if(avatarStudio.scene)avatarStudio.scene.art={};
  avatarStudio.draft.options.art[kind]=image;
  avatarStudio.dirty=true;
  avatarRenderArt();
}

function avatarRender() {
  const draft=avatarStudio.draft;
  const editor=avatarInput('editor');
  editor.hidden=!draft.id;
  avatarInput('restore').hidden=!draft.has_previous;
  const warning=avatarInput('material-warnings');
  const materials=draft.analysis?.missing_textures||[];
  warning.hidden=!materials.length;
  warning.textContent=materials.length?'缺少贴图：'+materials.join('、')+'。选齐 PNG 后重新解析素材。':'';
  avatarStop();
  avatarStudio.scene=null;
  avatarStudio.viewer?.clear();
  avatarSeek(0);
  avatarStudio.dirty=false;
  if(!draft.id)return;
  const {analysis,options}=draft;
  avatarInput('mesh-count').textContent=analysis.skin_count+' 个蒙皮网格';
  avatarInput('event-count').textContent=Object.keys(analysis.events).length+' 段事件';
  for(const [id,key] of Object.entries(avatarNumeric))avatarInput(id).value=options[key];
  ['x','y','z'].forEach((axis,i)=>{avatarInput('offset-'+axis).value=options.weapon_offset[i]});
  avatarInput('flip').checked=options.flip;
  avatarInput('bones').replaceChildren(...Object.entries(avatarAnchors).map(([key,label])=>{
    const select=document.createElement('select');
    select.name=key;
    select.append(avatarOption('','选择骨骼'),...analysis.bones.map(bone=>avatarOption(bone,bone)));
    select.value=key==='skin_root'?options.skin_root:options.anchors[key];
    return avatarLabel(label,select);
  }));
  avatarInput('mappings').replaceChildren(...analysis.slots.map(slot=>{
    const select=document.createElement('select');
    const loop=(slot.wrap&2)!==0?'循环':'单次';
    select.append(avatarOption('','未绑定'),...analysis.animations.map(clip=>avatarOption(clip,clip)));
    select.value=options.motions[slot.name];
    select.addEventListener('change',()=>{
      options.motions[slot.name]=select.value;avatarStudio.dirty=true;avatarCount();
    });
    return avatarLabel(slot.name+' · '+slot.duration.toFixed(2)+' 秒 · '+loop,select);
  }));
  const motion=avatarInput('play-motion');
  motion.replaceChildren(avatarOption('','绑定姿势'),...analysis.slots.map(slot=>avatarOption(slot.name,slot.name)));
  if(options.motions.mot_0100_wait)motion.value='mot_0100_wait';
  avatarInput('event').replaceChildren(avatarOption('','选择事件'),...Object.keys(analysis.events).sort().map(name=>avatarOption(name,name)));
  avatarChangeMotion();
  avatarCount();
  avatarRenderArt();
}

function avatarReadForm() {
  const draft=avatarStudio.draft.options;
  for(const [id,key] of Object.entries(avatarNumeric)){
    const control=avatarInput(id);
    if(!control.value||control.validity.rangeOverflow||control.validity.rangeUnderflow)throw new Error('请检查模型的数值设置');
    draft[key]=Number(control.value);
  }
  draft.flip=avatarInput('flip').checked;
  draft.weapon_offset=['x','y','z'].map(axis=>Number(avatarInput('offset-'+axis).value));
  for(const select of avatarInput('bones').querySelectorAll('select')){
    if(select.name==='skin_root')draft.skin_root=select.value;
    else draft.anchors[select.name]=select.value;
  }
}

async function avatarSave() {
  avatarReadForm();
  if(!avatarStudio.dirty)return;
  const result=await avatarRequest('/save','PUT',JSON.stringify(avatarStudio.draft.options));
  avatarStudio.draft.revision=result.revision;
  avatarStudio.dirty=false;
}

function avatarSeek(time) {
  const duration=avatarStudio.scene?.duration||0;
  avatarStudio.time=Math.min(duration,Math.max(0,time));
  avatarInput('seek').max=String(duration||1);
  avatarInput('seek').value=String(avatarStudio.time);
  avatarInput('time').textContent=avatarStudio.time.toFixed(2)+' / '+duration.toFixed(2)+' 秒';
  if(avatarStudio.scene)avatarStudio.viewer.draw(avatarStudio.time);
}

function avatarStop() {
  avatarStudio.playing=false;
  cancelAnimationFrame(avatarStudio.tick);
  avatarInput('play').textContent='播放';
}

function avatarPlay() {
  if(!avatarStudio.scene){avatarMessage('请先生成预览');return}
  if(avatarStudio.playing){avatarStop();return}
  if(avatarStudio.time>=avatarStudio.scene.duration)avatarSeek(0);
  avatarStudio.playing=true;
  avatarInput('play').textContent='暂停';
  let previous=performance.now();
  function advance(now){
    if(!avatarStudio.playing||state.currentView!=='custom-avatar'){avatarStop();return}
    const time=avatarStudio.time+(now-previous)/1000*Number(avatarInput('speed').value);
    previous=now;
    avatarSeek(time);
    if(time>=avatarStudio.scene.duration){
      const slot=avatarStudio.draft.analysis.slots.find(item=>item.name===avatarStudio.scene.motion);
      if(!slot||!(slot.wrap&2)){avatarStop();return}
      avatarSeek(0);
    }
    avatarStudio.tick=requestAnimationFrame(advance);
  }
  avatarStudio.tick=requestAnimationFrame(advance);
}

async function avatarBuildPreview() {
  avatarStop();
  avatarMessage('正在准备模型、贴图和动作…');
  await avatarSave();
  const motion=avatarInput('play-motion').value;
  if(motion&&!avatarStudio.draft.options.motions[motion])throw new Error('请先绑定所选动作');
  const payload=await avatarRequest('/preview','POST',JSON.stringify({motion}));
  if(!avatarStudio.viewer)avatarStudio.viewer=createAvatarPreview(avatarInput('stage'));
  avatarStudio.viewer.setScene(payload,Boolean(avatarStudio.scene));
  avatarStudio.scene=payload;
  avatarSeek(0);avatarEventList();avatarRenderArt();
  avatarMessage('已更新预览');
}

function wireAvatarStudio() {
  if(avatarStudio.wired)return;
  avatarStudio.wired=true;
  for(const field of ['model','weapon','textures','animations']){
    avatarInput(field).addEventListener('change',()=>{avatarInput('zip').value=''});
  }
  for(const field of ['scale','height','yaw','weapon-roll','offset-x','offset-y','offset-z','flip','bones']){
    avatarInput(field).addEventListener('change',()=>{avatarStudio.dirty=true});
  }
  avatarInput('import').addEventListener('click',()=>avatarJob(async()=>{
    avatarMessage('正在解析素材 ZIP…');
    avatarStudio.draft=await avatarRequest('/import','POST',await avatarInputArchive());
    avatarRender();
    avatarMessage('素材已解析，可配置动作与挂点');
  }));
  avatarInput('restore').addEventListener('click',()=>avatarJob(async()=>{
    avatarStudio.draft=await avatarRequest('/restore','POST','{}');
    avatarRender();avatarMessage('已切换素材草稿');
  }));
  avatarInput('save').addEventListener('click',()=>avatarJob(async()=>{
    await avatarSave();avatarMessage('草稿已保存');
  }));
  avatarInput('preview').addEventListener('click',()=>avatarJob(avatarBuildPreview));
  avatarInput('play-motion').addEventListener('change',()=>{
    avatarChangeMotion();
    if(avatarStudio.scene)avatarJob(avatarBuildPreview);
  });
  avatarInput('event').addEventListener('change',avatarEventList);
  avatarInput('play').addEventListener('click',avatarPlay);
  avatarInput('step').addEventListener('click',()=>{avatarStop();avatarSeek(avatarStudio.time+1/30)});
  avatarInput('seek').addEventListener('input',()=>{avatarStop();avatarSeek(Number(avatarInput('seek').value))});
  avatarInput('battle-view').addEventListener('click',()=>{
    avatarStudio.battle=!avatarStudio.battle;
    avatarInput('battle-view').textContent=avatarStudio.battle?'正面视角':'战斗视角';
    avatarStudio.viewer?.view(avatarStudio.battle);
  });
  avatarInput('export').addEventListener('click',()=>avatarJob(async()=>{
    await avatarSave();avatarMessage('正在生成模型、动作和图片资源包…');
    const bundle=await avatarRequest('/export','POST','{}');
    const url=URL.createObjectURL(bundle), link=document.createElement('a');
    link.href=url;link.download='avt_120-resource-update.zip';
    document.body.append(link);link.click();link.remove();
    setTimeout(()=>URL.revokeObjectURL(url),30000);
    avatarMessage('已导出资源更新包');
  }));
}

async function loadCustomAvatar() {
  wireAvatarStudio();
  avatarStudio.draft=await avatarRequest('');
  avatarRender();
  avatarMessage(avatarStudio.draft.id?'已载入保存的变身草稿':'选择 FBX、贴图和动作后解析素材');
}
