const QUICK_PHOTO_MAX_EDGE = 1280;
const QUICK_PHOTO_QUALITY = 0.72;

function canvasToBlob(canvas, type, quality) {
  return new Promise((resolve, reject) => {
    canvas.toBlob(blob => blob ? resolve(blob) : reject(new Error('浏览器无法编码照片')), type, quality);
  });
}

export async function encodeJpeg(source, sourceWidth, sourceHeight) {
  const scale = Math.min(1, QUICK_PHOTO_MAX_EDGE / Math.max(sourceWidth, sourceHeight));
  const width = Math.max(1, Math.round(sourceWidth * scale));
  const height = Math.max(1, Math.round(sourceHeight * scale));
  const canvas = document.createElement('canvas');
  canvas.width = width;
  canvas.height = height;
  const context = canvas.getContext('2d');
  if (!context) throw new Error('浏览器无法处理图片');
  // JPEG has no alpha channel; without a backdrop transparent pixels turn black.
  context.fillStyle = '#fff';
  context.fillRect(0, 0, width, height);
  context.drawImage(source, 0, 0, width, height);
  try {
    const blob = await canvasToBlob(canvas, 'image/jpeg', QUICK_PHOTO_QUALITY);
    if (blob.type !== 'image/jpeg') throw new Error('当前浏览器无法生成 JPEG');
    return { blob, width, height };
  } finally {
    canvas.width = 1;
    canvas.height = 1;
  }
}

async function decodeImage(file) {
  if (window.createImageBitmap) {
    try {
      const bitmap = await createImageBitmap(file, { imageOrientation: 'from-image' });
      return { source: bitmap, width: bitmap.width, height: bitmap.height, release: () => bitmap.close() };
    } catch {}
  }
  const url = URL.createObjectURL(file);
  const image = new Image();
  image.src = url;
  try {
    await image.decode();
  } catch (error) {
    URL.revokeObjectURL(url);
    throw error;
  }
  return { source: image, width: image.naturalWidth, height: image.naturalHeight, release: () => URL.revokeObjectURL(url) };
}

export async function compressImage(file) {
  try {
    const image = await decodeImage(file);
    try {
      const { blob } = await encodeJpeg(image.source, image.width, image.height);
      if (blob.size >= file.size) return null;
      const name = file.name.replace(/\.[^./\\]*$/, '') || 'image';
      return new File([blob], `${name}.jpg`, { type: 'image/jpeg', lastModified: file.lastModified });
    } finally {
      image.release();
    }
  } catch {
    return null;
  }

}
export async function createQuickPhoto(source, sourceWidth, sourceHeight) {
  if (!sourceWidth || !sourceHeight) throw new Error('摄像头画面尚未准备完成');
  const { blob, width, height } = await encodeJpeg(source, sourceWidth, sourceHeight);
  return { file: new File([blob], `quick-photo-${Date.now()}.jpg`, { type: 'image/jpeg' }), width, height };
}
