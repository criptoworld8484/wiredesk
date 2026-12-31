//! Frame scaling, stride-aware BGRA-to-RGB conversion, and JPEG encoding.

use jpeg_encoder::{ColorType, Encoder};

/// Compute even aspect-preserving target dimensions bounded by `max_width`.
pub fn compute_scaled_size(src_w: u32, src_h: u32, max_width: u32) -> (u32, u32) {
    if src_w == 0 || src_h == 0 {
        return (0, 0);
    }
    if max_width == 0 || src_w <= max_width {
        return (src_w, src_h);
    }
    let scale = max_width as f64 / src_w as f64;
    let out_w = ((src_w as f64 * scale).round() as u32 & !1).max(2);
    let out_h = ((src_h as f64 * scale).round() as u32 & !1).max(2);
    (out_w, out_h)
}

/// Single-pass stride-aware BGRA -> RGB conversion and optional scaling.
/// Uses fast direct copy on 1:1 size and nearest-neighbor scaling when downscaling.
pub fn bgra_scale_to_rgb(
    bgra: &[u8],
    src_w: u32,
    src_h: u32,
    src_stride: usize,
    dst_w: u32,
    dst_h: u32,
    out_rgb: &mut Vec<u8>,
) -> Result<(), String> {
    if src_w == 0 || src_h == 0 || dst_w == 0 || dst_h == 0 {
        return Err("Invalid zero image dimension".to_string());
    }
    let min_stride = src_w as usize * 4;
    if src_stride < min_stride {
        return Err(format!("Source stride {src_stride} smaller than {min_stride}"));
    }
    let required = (src_h as usize - 1) * src_stride + min_stride;
    if bgra.len() < required {
        return Err(format!(
            "Source buffer too small: {} bytes (expected >= {required})",
            bgra.len()
        ));
    }

    let dst_len = dst_w as usize * dst_h as usize * 3;
    out_rgb.clear();
    out_rgb.reserve(dst_len);

    if src_w == dst_w && src_h == dst_h {
        for y in 0..src_h as usize {
            let row_start = y * src_stride;
            let row = &bgra[row_start..row_start + min_stride];
            for px in row.chunks_exact(4) {
                out_rgb.push(px[2]); // R
                out_rgb.push(px[1]); // G
                out_rgb.push(px[0]); // B
            }
        }
        return Ok(());
    }

    // Precompute source X byte offsets once to keep the inner loop branch-free.
    let mut x_offsets = Vec::with_capacity(dst_w as usize);
    for dx in 0..dst_w {
        let sx = ((dx as u64 * src_w as u64) / dst_w as u64) as usize;
        x_offsets.push(sx * 4);
    }

    for dy in 0..dst_h {
        let sy = ((dy as u64 * src_h as u64) / dst_h as u64) as usize;
        let row_start = sy * src_stride;
        for &ox in &x_offsets {
            let idx = row_start + ox;
            out_rgb.push(bgra[idx + 2]); // R
            out_rgb.push(bgra[idx + 1]); // G
            out_rgb.push(bgra[idx]); // B
        }
    }
    Ok(())
}

/// Encode tightly packed RGB8 bytes into a JPEG buffer.
pub fn encode_jpeg_rgb(
    rgb: &[u8],
    width: u16,
    height: u16,
    quality: u8,
    out: &mut Vec<u8>,
) -> Result<(), String> {
    out.clear();
    let encoder = Encoder::new(&mut *out, quality);
    encoder
        .encode(rgb, width, height, ColorType::Rgb)
        .map_err(|e| format!("JPEG encode failed: {e}"))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn compute_scaled_size_preserves_aspect_and_even() {
        assert_eq!(compute_scaled_size(1920, 1080, 1280), (1280, 720));
        assert_eq!(compute_scaled_size(1280, 720, 1920), (1280, 720));
        assert_eq!(compute_scaled_size(0, 0, 1280), (0, 0));
        let (w, h) = compute_scaled_size(2560, 1440, 1001);
        assert_eq!(w % 2, 0);
        assert_eq!(h % 2, 0);
    }

    #[test]
    fn bgra_scale_to_rgb_handles_padded_stride_and_swizzle() {
        // 4x2 BGRA image with stride=24 (8 bytes padding per row)
        let mut bgra = vec![0u8; 2 * 24];
        // Pixel (0, 0) = pure red (B=0, G=0, R=255, A=255)
        bgra[0] = 0;
        bgra[1] = 0;
        bgra[2] = 255;
        bgra[3] = 255;
        // Pixel (2, 1) = pure blue (B=255, G=0, R=0, A=255)
        let p = 24 + 2 * 4;
        bgra[p] = 255;
        bgra[p + 1] = 0;
        bgra[p + 2] = 0;
        bgra[p + 3] = 255;

        let mut rgb = Vec::new();
        bgra_scale_to_rgb(&bgra, 4, 2, 24, 2, 2, &mut rgb).unwrap();
        assert_eq!(rgb.len(), 2 * 2 * 3);
        assert_eq!(&rgb[0..3], &[255, 0, 0]);
        assert_eq!(&rgb[9..12], &[0, 0, 255]);
    }

    #[test]
    fn encode_jpeg_produces_valid_markers() {
        let rgb = vec![64u8; 32 * 16 * 3];
        let mut jpeg = Vec::new();
        encode_jpeg_rgb(&rgb, 32, 16, 70, &mut jpeg).unwrap();
        assert!(jpeg.starts_with(&[0xFF, 0xD8]));
        assert!(jpeg.ends_with(&[0xFF, 0xD9]));
    }
}
