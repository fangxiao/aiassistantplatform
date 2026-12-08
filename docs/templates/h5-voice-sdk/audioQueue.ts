/**
 * 流式句子切分 + 并发预合成语音播报队列(反哺清单 P1-2)。
 * 解决移动端边生成边播报的延迟问题，支持 iOS Safari 首次手势 unlock 与随时打断。
 */

export interface AudioQueueOptions {
  /** 平台 TTS 接口地址，默认 /api/voice/tts */
  ttsEndpoint?: string;
  /** 可选附加请求头(如 Authorization: Bearer <token>) */
  getHeaders?: () => Record<string, string>;
  /** 初始音色，默认 zh-CN-XiaoyiNeural */
  defaultVoice?: string;
  onStateChange?: (isPlaying: boolean) => void;
}

interface QueueItem {
  promise: Promise<string | null>;
}

export class StreamingAudioQueue {
  private audio: HTMLAudioElement;
  private textBuffer = "";
  private queue: QueueItem[] = [];
  private playing = false;
  private muted = false;
  private voice: string;
  private ttsEndpoint: string;
  private getHeaders?: () => Record<string, string>;
  private runId = 0;
  private currentUrl: string | null = null;
  private onStateChange?: (isPlaying: boolean) => void;

  constructor(options: AudioQueueOptions = {}) {
    this.audio = new Audio();
    this.audio.preload = "auto";
    this.ttsEndpoint = options.ttsEndpoint ?? "/api/voice/tts";
    this.getHeaders = options.getHeaders;
    this.voice = options.defaultVoice ?? "zh-CN-XiaoyiNeural";
    this.onStateChange = options.onStateChange;
  }

  setVoice(voice: string): void {
    this.voice = voice;
  }

  setMuted(muted: boolean): void {
    this.muted = muted;
    if (muted) this.stop();
  }

  /** 在用户首次点击/触摸手势内同步调用，解锁 iOS Safari 后续异步播放权限。 */
  unlock(): void {
    try {
      this.audio.muted = true;
      const p = this.audio.play();
      if (p) {
        p.then(() => {
          this.audio.pause();
          this.audio.muted = false;
        }).catch(() => {
          this.audio.muted = false;
        });
      }
    } catch {
      this.audio.muted = false;
    }
  }

  pushDelta(chunk: string): void {
    if (this.muted) return;
    this.textBuffer += chunk;
    this.extractSentences(false);
  }

  flush(): void {
    if (this.muted) return;
    this.extractSentences(true);
  }

  stop(): void {
    this.runId += 1;
    this.textBuffer = "";
    this.queue = [];
    this.audio.pause();
    this.audio.currentTime = 0;
    if (this.currentUrl) {
      URL.revokeObjectURL(this.currentUrl);
      this.currentUrl = null;
    }
    this.playing = false;
    this.onStateChange?.(false);
  }

  private extractSentences(force: boolean): void {
    const pattern = /(?:[。！？!?\n]+|\.(?=\s|$))/g;
    // 大模型 TTS (MiMo / CosyVoice) 攒满 ~35 字完整语段再合成，连贯度显著更好
    const minLen = this.voice.startsWith("mimo:") || this.voice.startsWith("FunAudioLLM/") ? 35 : 16;
    let match: RegExpExecArray | null;
    let lastIndex = 0;

    while ((match = pattern.exec(this.textBuffer)) !== null) {
      const end = match.index + match[0].length;
      const candidate = this.textBuffer.slice(lastIndex, end).trim();
      if (candidate.length >= minLen || force) {
        this.enqueueSentence(candidate);
        lastIndex = end;
      }
    }
    if (lastIndex > 0) this.textBuffer = this.textBuffer.slice(lastIndex);
    if (force && this.textBuffer.trim()) {
      this.enqueueSentence(this.textBuffer.trim());
      this.textBuffer = "";
    }
  }

  private enqueueSentence(sentence: string): void {
    const clean = sentence.replace(/[#*`_~>\[\]]+/g, "").trim();
    if (!clean) return;
    const myRun = this.runId;
    const voice = this.voice;
    const extraHeaders = this.getHeaders ? this.getHeaders() : {};

    const promise = fetch(this.ttsEndpoint, {
      method: "POST",
      headers: { "Content-Type": "application/json", ...extraHeaders },
      body: JSON.stringify({ text: clean, voice }),
    })
      .then(async (res) => {
        if (!res.ok || myRun !== this.runId) return null;
        const blob = await res.blob();
        if (myRun !== this.runId) return null;
        return URL.createObjectURL(blob);
      })
      .catch(() => null);

    this.queue.push({ promise });
    if (!this.playing) void this.playNext(myRun);
  }

  private async playNext(myRun: number): Promise<void> {
    if (myRun !== this.runId) return;
    const next = this.queue.shift();
    if (!next) {
      this.playing = false;
      this.onStateChange?.(false);
      return;
    }

    this.playing = true;
    this.onStateChange?.(true);
    const url = await next.promise;
    if (!url || myRun !== this.runId) {
      if (url) URL.revokeObjectURL(url);
      void this.playNext(myRun);
      return;
    }

    if (this.currentUrl) URL.revokeObjectURL(this.currentUrl);
    this.currentUrl = url;
    this.audio.src = url;

    await new Promise<void>((resolve) => {
      const done = () => {
        this.audio.onended = null;
        this.audio.onerror = null;
        resolve();
      };
      this.audio.onended = done;
      this.audio.onerror = done;
      this.audio.play().catch(done);
    });

    if (myRun === this.runId) void this.playNext(myRun);
  }
}
