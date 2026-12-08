// Turns text into key presses for a remote host whose Korean IME uses the
// standard 2-beolsik (두벌식) layout. Hangul syllables are split into jamo
// and typed as the 2-beolsik keys; the host's IME composes them back.
// Letters need the IME in English mode and Hangul needs Korean mode, so a
// 한/영 (Lang1) tap is inserted at every switch, and the IME is put back in
// its starting mode at the end.
import { charToKey, KEY_CODES } from './hid';

export interface KeyStep {
  usage: number;
  shift: boolean;
  /** 한/영 tap; the host needs a moment after it before the next key. */
  toggle?: boolean;
}

const JAMO_KEYS: Record<string, string> = {
  ㅂ: 'q', ㅈ: 'w', ㄷ: 'e', ㄱ: 'r', ㅅ: 't', ㅛ: 'y', ㅕ: 'u', ㅑ: 'i', ㅐ: 'o', ㅔ: 'p',
  ㅁ: 'a', ㄴ: 's', ㅇ: 'd', ㄹ: 'f', ㅎ: 'g', ㅗ: 'h', ㅓ: 'j', ㅏ: 'k', ㅣ: 'l',
  ㅋ: 'z', ㅌ: 'x', ㅊ: 'c', ㅍ: 'v', ㅠ: 'b', ㅜ: 'n', ㅡ: 'm',
  ㅃ: 'Q', ㅉ: 'W', ㄸ: 'E', ㄲ: 'R', ㅆ: 'T', ㅒ: 'O', ㅖ: 'P',
};

// Compound vowels and finals are typed as their two parts.
const COMPOUND: Record<string, string> = {
  ㅘ: 'ㅗㅏ', ㅙ: 'ㅗㅐ', ㅚ: 'ㅗㅣ', ㅝ: 'ㅜㅓ', ㅞ: 'ㅜㅔ', ㅟ: 'ㅜㅣ', ㅢ: 'ㅡㅣ',
  ㄳ: 'ㄱㅅ', ㄵ: 'ㄴㅈ', ㄶ: 'ㄴㅎ', ㄺ: 'ㄹㄱ', ㄻ: 'ㄹㅁ', ㄼ: 'ㄹㅂ', ㄽ: 'ㄹㅅ',
  ㄾ: 'ㄹㅌ', ㄿ: 'ㄹㅍ', ㅀ: 'ㄹㅎ', ㅄ: 'ㅂㅅ',
};

const CHO = 'ㄱㄲㄴㄷㄸㄹㅁㅂㅃㅅㅆㅇㅈㅉㅊㅋㅌㅍㅎ';
const JUNG = 'ㅏㅐㅑㅒㅓㅔㅕㅖㅗㅘㅙㅚㅛㅜㅝㅞㅟㅠㅡㅢㅣ';
const JONG = ['', ...'ㄱㄲㄳㄴㄵㄶㄷㄹㄺㄻㄼㄽㄾㄿㅀㅁㅂㅄㅅㅆㅇㅈㅊㅋㅌㅍㅎ'];

/** Jamo for one Hangul character, or null if it isn't Hangul. */
function toJamo(ch: string): string[] | null {
  const code = ch.charCodeAt(0);
  if (code >= 0xac00 && code <= 0xd7a3) {
    const n = code - 0xac00;
    return [CHO[Math.floor(n / 588)], JUNG[Math.floor((n % 588) / 28)], JONG[n % 28]].filter(Boolean);
  }
  if (ch in JAMO_KEYS || ch in COMPOUND) return [ch];
  return null;
}

function jamoKeys(jamo: string): KeyStep[] {
  const parts = COMPOUND[jamo] ? Array.from(COMPOUND[jamo]) : [jamo];
  return parts.flatMap((j) => {
    const k = charToKey(JAMO_KEYS[j]);
    return k ? [k] : [];
  });
}

/**
 * Key steps for `text`, assuming the host IME starts in Korean mode when
 * `startKo` is true. Characters with no key on either layout are skipped.
 */
export function textToKeySteps(text: string, startKo: boolean): { steps: KeyStep[]; skipped: number } {
  const toggle: KeyStep = { usage: KEY_CODES.Lang1, shift: false, toggle: true };
  const steps: KeyStep[] = [];
  let ko = startKo;
  let skipped = 0;
  const ensure = (wantKo: boolean) => {
    if (ko !== wantKo) {
      steps.push(toggle);
      ko = wantKo;
    }
  };

  for (const ch of Array.from(text.replace(/\r\n?/g, '\n'))) {
    if (ch === '\n') {
      steps.push({ usage: KEY_CODES.Enter, shift: false });
      continue;
    }
    if (ch === '\t') {
      steps.push({ usage: KEY_CODES.Tab, shift: false });
      continue;
    }
    const jamo = toJamo(ch);
    if (jamo) {
      ensure(true);
      for (const j of jamo) steps.push(...jamoKeys(j));
      continue;
    }
    const k = charToKey(ch);
    if (!k) {
      skipped++;
      continue;
    }
    // Digits, symbols and space type the same in either IME mode.
    if (/[A-Za-z]/.test(ch)) ensure(false);
    steps.push(k);
  }
  ensure(startKo);
  return { steps, skipped };
}
