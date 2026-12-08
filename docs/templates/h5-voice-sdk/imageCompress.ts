/**
 * 前端拍照 Canvas 压缩工具(反哺清单 P1-2)。
 * 将手机原图(常 4~12MB)缩放至长边 <= 1024px 的 JPEG DataURL，降低流量与多模态首字延迟。
 */

export async function compressImageToDataUrl(
  file: File,
  maxSide = 1024,
  quality = 0.78,
): Promise<string> {
  const bitmap = await createImageBitmap(file);
  try {
    const scale = Math.min(1, maxSide / Math.max(bitmap.width, bitmap.height));
    const width = Math.max(1, Math.round(bitmap.width * scale));
    const height = Math.max(1, Math.round(bitmap.height * scale));
    const canvas = document.createElement("canvas");
    canvas.width = width;
    canvas.height = height;
    const ctx = canvas.getContext("2d");
    if (!ctx) throw new Error("Canvas 2D context 不可用");
    ctx.drawImage(bitmap, 0, 0, width, height);
    return canvas.toDataURL("image/jpeg", quality);
  } finally {
    bitmap.close();
  }
}
