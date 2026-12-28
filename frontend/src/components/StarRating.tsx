import { useRef, useState } from "react";

import { useLang } from "@/lib/i18n";

// clave del diccionario por rating; el texto lo resuelve t() en el componente
const LABEL_KEYS: Record<number, string> = {
  0.5: "modal.star0_5",
  1: "modal.star1",
  1.5: "modal.star1_5",
  2: "modal.star2",
  2.5: "modal.star2_5",
  3: "modal.star3",
  3.5: "modal.star3_5",
  4: "modal.star4",
  4.5: "modal.star4_5",
  5: "modal.star5",
};

const SIZES = {
  sm: "size-7",
  md: "size-9",
  lg: "size-11",
};

// px reales detrás de cada clase de arriba (Tailwind size-N = N*4px) -- hace
// falta el número para calcular cuánto agrandar el hit-target invisible
const SIZE_PX: Record<keyof typeof SIZES, number> = { sm: 28, md: 36, lg: 44 };

// mínimo táctil recomendado (Apple HIG / Material Design). El ícono visual
// puede quedar chico -- lo que tiene que medir esto es la ZONA DE TOQUE
// (reporte de Matías: en el celular las mitades de estrella son
// imposibles de acertar, miden 14-22px de ancho reales).
const MIN_TAP = 44;

const STAR_PATH = "M50 4 61 36 95 36 68 56 79 90 50 70 21 90 32 56 5 36 39 36Z";

function formatRating(value: number): string {
  return Number.isInteger(value) ? String(value) : `${Math.floor(value)}½`;
}

export function StarRating({
  value,
  onChange,
  disabled = false,
  size = "md",
  showLabel = true,
  label,
}: {
  value?: number | null;
  onChange: (rating: number) => void;
  disabled?: boolean;
  size?: keyof typeof SIZES;
  showLabel?: boolean;
  label?: string;
}) {
  const { t } = useLang();
  const [preview, setPreview] = useState<number | null>(null);
  // en touch no hay hover -- así que hoy el primer tap ya manda el request,
  // sin ningún paso para corregir un dedo que erró el target (reporte de
  // Matías: "difícil... cambiar de puntuación"). Con puntero coarse, el tap
  // arma PREVIEW nomás; recién un 2do tap en la MISMA estrella confirma y
  // llama a onChange. En mouse/teclado el hover ya cumple ese rol de
  // preview, así que ahí se sigue confirmando al primer click, como siempre.
  const [pendingTap, setPendingTap] = useState<number | null>(null);
  const [isCoarsePointer] = useState(
    () => typeof window !== "undefined" && (window.matchMedia?.("(hover: none)").matches ?? false),
  );
  const shown = preview ?? value ?? 0;

  function activate(rating: number) {
    if (isCoarsePointer) {
      if (pendingTap === rating) {
        setPendingTap(null);
        onChange(rating);
      } else {
        setPendingTap(rating);
        setPreview(rating);
      }
      return;
    }
    onChange(rating);
  }

  // En touch no hay hover y las mitades de estrella son sub-dedo. La fila es
  // una pista táctil: un TAP en una estrella pone esa estrella ENTERA (el gesto
  // natural, y el caso común); ARRASTRAR afina a pasos de 0.5 con el relleno
  // siguiendo el dedo en vivo. Antes todo era un slider continuo y el cuerpo de
  // cada estrella quedaba partido 50/50 entre media y entera -> tapear una
  // estrella era una moneda al aire y "solo salían medios puntos".
  const rowRef = useRef<HTMLDivElement>(null);
  const [dragging, setDragging] = useState(false);
  const dragMoved = useRef(false);
  const dragStartX = useRef(0);

  function posFromClientX(clientX: number): number {
    const el = rowRef.current;
    if (!el) return 0;
    const { left, width } = el.getBoundingClientRect();
    return Math.min(1, Math.max(0, (clientX - left) / width)) * 5; // 0..5 en unidades de estrella
  }
  const snapWhole = (pos: number) => Math.min(5, Math.max(1, Math.ceil(pos))); // tap -> estrella entera
  const snapHalf = (pos: number) => Math.min(5, Math.max(0.5, Math.ceil(pos * 2) / 2)); // drag -> 0.5

  function onDragStart(e: React.PointerEvent) {
    if (disabled) return;
    e.currentTarget.setPointerCapture(e.pointerId);
    setDragging(true);
    setPendingTap(null);
    dragMoved.current = false;
    dragStartX.current = e.clientX;
    setPreview(snapWhole(posFromClientX(e.clientX)));
  }
  function onDragMove(e: React.PointerEvent) {
    if (!dragging) return;
    if (Math.abs(e.clientX - dragStartX.current) > 6) dragMoved.current = true;
    const pos = posFromClientX(e.clientX);
    setPreview(dragMoved.current ? snapHalf(pos) : snapWhole(pos));
  }
  function onDragEnd(e: React.PointerEvent) {
    if (!dragging) return;
    const pos = posFromClientX(e.clientX);
    const rating = dragMoved.current ? snapHalf(pos) : snapWhole(pos);
    setDragging(false);
    setPreview(null);
    onChange(rating);
  }

  // el navegador se quedó con el gesto (era un scroll): no es un puntaje
  function onDragCancel() {
    setDragging(false);
    setPreview(null);
  }

  const starPx = SIZE_PX[size];
  // cuánto crece el botón invisible más allá del ícono dibujado: vertical
  // repartido arriba/abajo, horizontal solo hacia el borde EXTERNO de cada
  // mitad (el borde interno queda fijo en el centro para no correr el
  // límite entre "media estrella" y "estrella entera"). Puede pisar la zona
  // del vecino -- a propósito, un target grande con overlap es preferible a
  // uno angosto e inalcanzable.
  const vPad = Math.max(0, (MIN_TAP - starPx) / 2);
  const hPad = Math.max(0, MIN_TAP - starPx / 2);

  return (
    <div className="text-center" onMouseLeave={() => setPreview(null)}>
      <div className="relative inline-block">
      <div
        ref={rowRef}
        role="radiogroup"
        aria-label={label ?? t("modal.yourRating")}
        className={`inline-flex items-center justify-center ${disabled ? "opacity-50" : ""}`}
      >
        {[0, 1, 2, 3, 4].map((index) => {
          const fill = Math.max(0, Math.min(1, shown - index));
          return (
            <span key={index} className={`relative block ${SIZES[size]}`}>
              <svg viewBox="0 0 100 100" aria-hidden="true" className="absolute inset-0 size-full text-foreground/20">
                <path d={STAR_PATH} fill="currentColor" />
              </svg>
              <svg
                viewBox="0 0 100 100"
                aria-hidden="true"
                className="pointer-events-none absolute inset-0 size-full text-accent"
                style={{ clipPath: `inset(0 ${100 - fill * 100}% 0 0)` }}
              >
                <path d={STAR_PATH} fill="currentColor" />
              </svg>
              {[0.5, 1].map((half) => {
                const rating = index + half;
                const isLeft = half === 0.5;
                return (
                  <button
                    key={half}
                    type="button"
                    role="radio"
                    aria-checked={value === rating}
                    aria-label={t("modal.starsAria", {
                      n: formatRating(rating),
                      label: t(LABEL_KEYS[rating]),
                    })}
                    title={t("modal.starsTitle", {
                      n: formatRating(rating),
                      label: t(LABEL_KEYS[rating]),
                    })}
                    disabled={disabled}
                    onMouseEnter={() => setPreview(rating)}
                    onFocus={() => setPreview(rating)}
                    onBlur={() => setPreview(null)}
                    onClick={() => activate(rating)}
                    style={{
                      top: -vPad,
                      bottom: -vPad,
                      left: isLeft ? -hPad : "50%",
                      right: isLeft ? "50%" : -hPad,
                    }}
                    className="absolute z-10 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent"
                  />
                );
              })}
            </span>
          );
        })}
      </div>
        {/* touch: capa deslizable sobre las estrellas (arriba de los botones
            por mitad, que quedan solo para mouse/teclado/lector) */}
        {isCoarsePointer && !disabled && (
          <div
            className="absolute inset-0 z-20 cursor-grab active:cursor-grabbing"
            // pan-y y no none: con none, scrollear la página arrancando sobre las
            // estrellas no scrolleaba y dejaba un puntaje sin querer
            style={{ touchAction: "pan-y" }}
            onPointerDown={onDragStart}
            onPointerMove={onDragMove}
            onPointerUp={onDragEnd}
            onPointerCancel={onDragCancel}
          />
        )}
      </div>
      {showLabel && (
        <div className="mt-1 min-h-4 font-mono text-[9px] uppercase tracking-wider text-muted-foreground">
          {pendingTap !== null
            ? t("modal.tapToConfirm", { n: formatRating(pendingTap), label: t(LABEL_KEYS[pendingTap]) })
            : shown
              ? t("modal.starsTitle", { n: formatRating(shown), label: t(LABEL_KEYS[shown]) })
              : t("modal.pickRating")}
        </div>
      )}
    </div>
  );
}
