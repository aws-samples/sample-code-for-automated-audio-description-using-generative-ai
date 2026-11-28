// Narration languages offered on the Trigger page. Keep in sync with LANGUAGES
// in backend/lambdas/validate_input/lambda_function.py, which is the
// authoritative list: ValidateInput rejects anything not listed there before
// any paid step runs. The first voice of each language is its default; every
// voice supports the Polly generative engine, with neural as the fallback.

export interface NarrationLanguage {
  code: string;
  name: string;
  voices: string[];
}

export const NARRATION_LANGUAGES: NarrationLanguage[] = [
  { code: "en-US", name: "English (United States)", voices: ["Matthew", "Ruth", "Danielle", "Stephen"] },
  { code: "en-GB", name: "English (United Kingdom)", voices: ["Brian", "Amy"] },
  { code: "es-ES", name: "Spanish (Spain)", voices: ["Lucia", "Sergio"] },
  { code: "es-US", name: "Spanish (United States)", voices: ["Lupe", "Pedro"] },
  { code: "es-MX", name: "Spanish (Mexico)", voices: ["Mia", "Andres"] },
  { code: "fr-FR", name: "French (France)", voices: ["Lea", "Remi"] },
  { code: "fr-CA", name: "French (Canada)", voices: ["Gabrielle", "Liam"] },
  { code: "de-DE", name: "German (Germany)", voices: ["Vicki", "Daniel"] },
  { code: "it-IT", name: "Italian (Italy)", voices: ["Bianca"] },
  { code: "pt-BR", name: "Portuguese (Brazil)", voices: ["Camila"] },
];

export const DEFAULT_LANGUAGE_CODE = "en-US";

export function findLanguage(code: string): NarrationLanguage {
  return (
    NARRATION_LANGUAGES.find((l) => l.code === code) ?? NARRATION_LANGUAGES[0]
  );
}
