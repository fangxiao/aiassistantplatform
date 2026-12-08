# 移动端 H5 流式语音交互 SDK 模板

> 沉淀自 `travel-guide` 实战（兼容 iOS Safari 与微信内置浏览器），可直接复制到任意基于 AgentPlatform 的 H5 / 小程序 WebView 项目中使用。

## 包含模块

| 文件 | 能力 |
| :--- | :--- |
| `audioQueue.ts` | `StreamingAudioQueue`：接收 SSE `delta` 实时切句、并发预合成 `/api/voice/tts`、iOS Safari 首次手势 `unlock()`、随时打断 `stop()` |
| `holdToTalk.ts` | `HoldToTalkRecorder`：微信式按住说话 + 上滑取消、250ms 尾音防吞字、iOS `mp4` / Chrome `webm` 自适应 |
| `imageCompress.ts` | `compressImageToDataUrl`：拍照 Canvas 压缩（长边 ≤ 1024px, JPEG 0.78）供多模态视觉提问 |

## 快速接入示例

```ts
import { StreamingAudioQueue } from "./audioQueue";
import { HoldToTalkRecorder } from "./holdToTalk";

const queue = new StreamingAudioQueue({
  ttsEndpoint: "https://ai-api.ailearning.top/api/voice/tts",
  getHeaders: () => ({ Authorization: `Bearer ${token}` }),
  defaultVoice: "mimo:冰糖",
});

// 1. 首次触摸/点击时解锁 iOS 音频权限
button.addEventListener("touchstart", () => queue.unlock(), { once: true });

// 2. 收到 AgentPlatform SSE delta 时喂入队列
queue.pushDelta(deltaText);
// SSE done 时冲刷剩余文本
queue.flush();

// 3. 录音上传 /api/voice/asr
const recorder = new HoldToTalkRecorder({
  onRecorded: async (blob, filename) => {
    const fd = new FormData();
    fd.append("file", blob, filename);
    fd.append("lang", "zh");
    const res = await fetch("https://ai-api.ailearning.top/api/voice/asr", {
      method: "POST",
      headers: { Authorization: `Bearer ${token}` },
      body: fd,
    });
    const { text } = await res.json();
    console.log("识别文本:", text);
  },
});
```
