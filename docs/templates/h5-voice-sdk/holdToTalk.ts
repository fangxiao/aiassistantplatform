/**
 * 微信式「按住说话 + 上滑取消」录音控制器(反哺清单 P1-2)。
 * - 自动选择 iOS Safari (mp4) / Chrome (webm) 兼容 MIME;
 * - 松手自带 250ms 尾音缓冲，避免吞掉最后一个字;
 * - 过滤误触短按(< 450ms)。
 */

export interface HoldToTalkOptions {
  /** 尾音缓冲毫秒数，默认 250ms */
  tailBufferMs?: number;
  /** 最短有效录音毫秒数，默认 450ms */
  minDurationMs?: number;
  /** 上滑取消判定像素距离，默认 60px */
  cancelSwipePx?: number;
  onRecorded: (blob: Blob, filename: string) => void | Promise<void>;
  onCancel?: () => void;
  onError?: (err: Error) => void;
}

export class HoldToTalkRecorder {
  private recorder: MediaRecorder | null = null;
  private stream: MediaStream | null = null;
  private chunks: Blob[] = [];
  private startTs = 0;
  private startY = 0;
  private canceled = false;
  private options: Required<Pick<HoldToTalkOptions, "tailBufferMs" | "minDurationMs" | "cancelSwipePx">> &
    HoldToTalkOptions;

  constructor(options: HoldToTalkOptions) {
    this.options = {
      tailBufferMs: 250,
      minDurationMs: 450,
      cancelSwipePx: 60,
      ...options,
    };
  }

  async start(clientY = 0): Promise<void> {
    this.canceled = false;
    this.startY = clientY;
    this.chunks = [];
    try {
      this.stream = await navigator.mediaDevices.getUserMedia({ audio: true });
      const mime = MediaRecorder.isTypeSupported("audio/webm;codecs=opus")
        ? "audio/webm;codecs=opus"
        : MediaRecorder.isTypeSupported("audio/mp4")
          ? "audio/mp4"
          : "";
      this.recorder = mime ? new MediaRecorder(this.stream, { mimeType: mime }) : new MediaRecorder(this.stream);
      this.recorder.ondataavailable = (e) => {
        if (e.data && e.data.size > 0) this.chunks.push(e.data);
      };
      this.recorder.onstop = () => {
        const duration = Date.now() - this.startTs;
        this.releaseStream();
        if (this.canceled || duration < this.options.minDurationMs || this.chunks.length === 0) {
          this.options.onCancel?.();
          return;
        }
        const mimeType = this.recorder?.mimeType || "audio/webm";
        const ext = mimeType.includes("mp4") ? "m4a" : "webm";
        const blob = new Blob(this.chunks, { type: mimeType });
        void this.options.onRecorded(blob, `recording.${ext}`);
      };
      this.startTs = Date.now();
      this.recorder.start();
    } catch (err) {
      this.releaseStream();
      this.options.onError?.(err instanceof Error ? err : new Error(String(err)));
    }
  }

  move(clientY: number): boolean {
    if (this.startY - clientY >= this.options.cancelSwipePx) {
      this.canceled = true;
    }
    return this.canceled;
  }

  stop(forceCancel = false): void {
    if (forceCancel) this.canceled = true;
    const rec = this.recorder;
    if (!rec || rec.state === "inactive") {
      this.releaseStream();
      return;
    }
    if (this.canceled) {
      rec.stop();
      return;
    }
    window.setTimeout(() => {
      if (rec.state !== "inactive") rec.stop();
    }, this.options.tailBufferMs);
  }

  private releaseStream(): void {
    this.stream?.getTracks().forEach((t) => t.stop());
    this.stream = null;
  }
}
