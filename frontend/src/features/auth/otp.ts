export const OTP_CODE_LENGTH = 6;

export function sanitizeOtpDigits(raw: string): string {
  return raw.replace(/\D/g, "").slice(0, OTP_CODE_LENGTH);
}
