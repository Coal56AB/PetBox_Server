"use strict";
const VOICE_SECONDS=15;
const VOICE_RATE=16000;

// Оценка уровня фона, короткий запас перед речью и пауза в конце фразы.
class VoiceActivity {
  constructor(rate,noise=.003) {
    this.rate=rate;this.noise=noise;this.calibration=0;this.preRoll=[];this.preDuration=0;
    this.candidate=null;this.phrase=null;
  }
  level(samples) {
    let sum=0,squares=0;
    for(const sample of samples){sum+=sample;squares+=sample*sample;}
    const mean=sum/samples.length;
    return Math.sqrt(Math.max(0,squares/samples.length-mean*mean));
  }
  remember(samples,dt) {
    this.preRoll.push(samples);this.preDuration+=dt;
    while(this.preRoll.length>1&&this.preDuration-this.preRoll[0].length/this.rate>=.32)
      this.preDuration-=this.preRoll.shift().length/this.rate;
  }
  frame(samples) {
    const dt=samples.length/this.rate,level=this.level(samples);
    if(this.calibration<.22) {
      this.noise=Math.max(.001,this.calibration?Math.min(this.noise,level):Math.max(this.noise,level));
      this.calibration+=dt;this.remember(samples,dt);return null;
    }
    if(this.phrase) {
      const phrase=this.phrase;phrase.chunks.push(samples);phrase.duration+=dt;
      phrase.silence=level>=Math.max(.006,this.noise*1.7)?0:phrase.silence+dt;
      return phrase.silence>=.7||phrase.duration>=VOICE_SECONDS?phrase.chunks:null;
    }
    const loud=level>=Math.max(.009,this.noise*2.6);
    if(loud&&!this.candidate) {
      this.candidate={chunks:[...this.preRoll],duration:this.preDuration,age:0,loud:0,quiet:0,min:level,max:level,energy:0};
    }
    if(this.candidate) {
      const candidate=this.candidate;candidate.chunks.push(samples);candidate.duration+=dt;candidate.age+=dt;
      if(loud) {
        candidate.loud+=dt;candidate.quiet=0;
        candidate.min=Math.min(candidate.min,level);candidate.max=Math.max(candidate.max,level);candidate.energy+=level*dt;
      }else candidate.quiet+=dt;
      // Отдельные щелчки не открывают фразу, устойчивый шум повышает порог.
      if(candidate.loud>=.18&&(candidate.max>=candidate.min*1.35||candidate.quiet>=.06)) {
        this.phrase={chunks:candidate.chunks,duration:candidate.duration,silence:candidate.quiet};
        this.candidate=null;this.preRoll=[];this.preDuration=0;return null;
      }
      if(candidate.quiet>=.12||candidate.age>=.65) {
        if(candidate.age>=.65&&candidate.loud>=.5)this.noise=Math.max(this.noise,candidate.energy/candidate.loud*.8);
        this.candidate=null;
      }
    } else if(!loud) {
      this.noise=Math.max(.001,this.noise*.96+level*.04);
    }
    this.remember(samples,dt);return null;
  }
}

function voiceWav(chunks,rate) {
  const length=chunks.reduce((total,chunk)=>total+chunk.length,0);
  if(!length)throw new Error("no_speech");
  const samples=new Float32Array(length);
  let offset=0;
  for(const chunk of chunks){samples.set(chunk,offset);offset+=chunk.length;}
  const count=Math.min(VOICE_RATE*VOICE_SECONDS,Math.floor(length*VOICE_RATE/rate));
  const bytes=new Uint8Array(44+count*2),view=new DataView(bytes.buffer);
  const tag=(index,text)=>{for(let i=0;i<text.length;i++)bytes[index+i]=text.charCodeAt(i);};
  tag(0,"RIFF");view.setUint32(4,bytes.length-8,true);tag(8,"WAVE");tag(12,"fmt ");
  view.setUint32(16,16,true);view.setUint16(20,1,true);view.setUint16(22,1,true);
  view.setUint32(24,VOICE_RATE,true);view.setUint32(28,VOICE_RATE*2,true);
  view.setUint16(32,2,true);view.setUint16(34,16,true);tag(36,"data");view.setUint32(40,count*2,true);
  // Усреднение исходных отсчётов по интервалам выходной частоты.
  for(let i=0;i<count;i++) {
    const start=Math.floor(i*rate/VOICE_RATE),end=Math.max(start+1,Math.floor((i+1)*rate/VOICE_RATE));
    let value=0;for(let j=start;j<end;j++)value+=samples[j]||0;
    value=Math.max(-1,Math.min(1,value/(end-start)));
    view.setInt16(44+i*2,Math.round(value*(value<0?32768:32767)),true);
  }
  let binary="";for(let i=0;i<bytes.length;i+=32768)binary+=String.fromCharCode(...bytes.subarray(i,i+32768));
  return btoa(binary);
}

class BrowserVoice {
  constructor() {
    this.context=null;this.stream=null;this.source=null;this.capture=null;this.player=null;
    this.generation=0;this.playbackGeneration=0;this.closed=false;
  }
  async start(onFrame,onLost) {
    if(!window.isSecureContext)throw new Error("microphone_insecure");
    if(!navigator.mediaDevices?.getUserMedia||!window.AudioContext||!window.AudioWorkletNode)
      throw new Error("microphone_unsupported");
    const generation=++this.generation;
    this.stopPlayback();
    try {this.context ||= new AudioContext();}
    catch {throw new Error("microphone_audio_unavailable");}
    const context=this.context;
    if(!context.audioWorklet?.addModule)throw new Error("microphone_unsupported");
    const ready=context.resume().then(()=>true,()=>false);
    const stream=this.stream?.active?this.stream:await navigator.mediaDevices.getUserMedia({audio:{channelCount:1,echoCancellation:true,noiseSuppression:true},video:false});
    if(this.closed||generation!==this.generation){stream.getTracks().forEach(track=>track.stop());return false;}
    this.stream=stream;
    try {
      if(!await ready)throw new Error("microphone_audio_unavailable");
      if(!this.moduleLoaded){
        try {await context.audioWorklet.addModule("/web/voice-capture.js");this.moduleLoaded=true;}
        catch {throw new Error("microphone_audio_unavailable");}
      }
      if(this.closed||generation!==this.generation)return false;
      this.source=context.createMediaStreamSource(stream);
      this.capture=new AudioWorkletNode(context,"petbox-voice-capture",{channelCount:1});
      this.capture.port.onmessage=event=>{if(generation===this.generation)onFrame(event.data,context.sampleRate);};
      this.source.connect(this.capture);this.capture.connect(context.destination);
      stream.getAudioTracks().forEach(track=>{
        track.onended=()=>{if(generation===this.generation)onLost?.();};
        track.enabled=true;
      });
      return true;
    } catch(error){if(generation===this.generation)this.cancel();throw error;}
  }
  pause() {
    ++this.generation;
    if(this.capture){this.capture.port.onmessage=null;this.capture.disconnect();this.capture.port.close();this.capture=null;}
    if(this.source){this.source.disconnect();this.source=null;}
    if(this.stream)this.stream.getAudioTracks().forEach(track=>track.enabled=false);
  }
  cancel() {
    this.pause();
    if(this.stream){this.stream.getTracks().forEach(track=>track.stop());this.stream=null;}
  }
  async play(encoded,onEnd) {
    this.stopPlayback();
    const generation=this.playbackGeneration;
    const context=this.context ||= new AudioContext();
    await context.resume();
    const raw=Uint8Array.from(atob(encoded),character=>character.charCodeAt(0));
    const buffer=await context.decodeAudioData(raw.buffer);
    if(this.closed||generation!==this.playbackGeneration)return false;
    const player=context.createBufferSource();this.player={node:player,onEnd};
    player.buffer=buffer;player.connect(context.destination);
    player.onended=()=>{if(this.player?.node===player){this.player=null;onEnd();}};
    player.start();return true;
  }
  stopPlayback() {
    ++this.playbackGeneration;
    if(!this.player)return;
    const {node,onEnd}=this.player;this.player=null;node.onended=null;node.stop();node.disconnect();onEnd();
  }
  dispose() {
    this.closed=true;this.cancel();this.stopPlayback();
    this.context?.close().catch(()=>{});
  }
}
