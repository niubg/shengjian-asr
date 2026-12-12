// Average source samples into 16 kHz output and keep fractional phase across render blocks.
class PCMProcessor extends AudioWorkletProcessor {
  constructor() {
    super();
    this.phase = 0;
    this.sum = 0;
    this.count = 0;
    this.used = 0;
    this.packet = new Int16Array(3200);
    this.stopped = false;
    this.paused = false;
    this.port.onmessage = ({data}) => {
      if (this.stopped) return;
      if (data === 'resume') { this.paused = false; return; }
      this.paused = data === 'pause';
      this.stopped = data === 'stop';
      if (this.used) this.port.postMessage(this.packet.slice(0, this.used).buffer);
      this.used = this.sum = this.count = this.phase = 0;
      this.port.postMessage(this.paused ? 'paused' : 'flushed');
    };
  }

  process(inputs) {
    const samples = inputs[0]?.[0];
    if (this.stopped || this.paused || !samples) return true;
    for (const sample of samples) {
      this.sum += sample;
      this.count++;
      this.phase += 16000;
      if (this.phase < sampleRate) continue;
      this.phase -= sampleRate;
      this.packet[this.used++] = Math.round(Math.max(-1, Math.min(1, this.sum / this.count)) * 32767);
      this.sum = 0;
      this.count = 0;
      if (this.used === this.packet.length) {
        this.port.postMessage(this.packet.buffer, [this.packet.buffer]);
        this.packet = new Int16Array(3200);
        this.used = 0;
      }
    }
    return true;
  }
}
registerProcessor('pcm', PCMProcessor);
