import type { Lang } from "./i18n";

// El backend nombra los géneros en español (son también sus claves internas,
// ver tmdb_client.GENRE_ID_NAME_MAP), así que se traducen al mostrarlos.
const EN: Record<string, string> = {
  Acción: "Action",
  "Acción y aventura": "Action & adventure",
  Animación: "Animation",
  Aventura: "Adventure",
  Bélica: "War",
  "Bélica y política": "War & politics",
  "Ciencia ficción": "Sci-fi",
  "Ciencia ficción y fantasía": "Sci-fi & fantasy",
  Comedia: "Comedy",
  Crimen: "Crime",
  Documental: "Documentary",
  Familia: "Family",
  Fantasía: "Fantasy",
  Historia: "History",
  Infantil: "Kids",
  Misterio: "Mystery",
  Música: "Music",
  Noticias: "News",
  Otros: "Other",
  Telenovela: "Soap",
  Terror: "Horror",
};

export function genreName(name: string, lang: Lang): string {
  return lang === "en" ? (EN[name] ?? name) : name;
}
