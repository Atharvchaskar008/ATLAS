# Gemini image prompts — A.T.L.A.S. 5-slide deck

Generate each at **Google AI Studio** or **gemini.google.com** (Nano Banana /
Imagen). Save into `deck/images/` with the **exact filename given**, then run
`deck/build.ps1`. The deck renders with labelled placeholders until then, so you
can build and look at it before the images exist.

**Aspect ratio: 3:2 landscape** for all five. Ask for it explicitly — Gemini
defaults to square and a square will crop badly in the layout.

Two rules that matter for every prompt below:

- **No text, no words, no signage, no numbers inside the image.** AI renders
  text as garbled pseudo-letters and a judge will spot it instantly. Every
  label in this deck is live HTML sitting on top of the image.
- **No logos and no recognisable real company branding.**

---

## `slide1.jpg` — the human problem

> Editorial documentary photograph, Indian middle-class couple in their
> thirties standing inside an unfinished concrete apartment under construction
> in Mumbai, looking at each other with uncertainty and worry. Bare grey
> concrete walls, exposed rebar, scaffolding, dusty light falling through an
> unglazed window opening. Natural available light, muted desaturated colour
> palette, shallow depth of field, shot on 35mm lens. Photojournalism style,
> candid and unposed, serious documentary mood. No text, no signage, no logos.
> 3:2 landscape.

## `slide2.jpg` — many parties, one asset

> Editorial documentary photograph, five Indian professionals seated around a
> plain table in a bare office, mid-negotiation over property papers — a
> broker gesturing, a bank officer reading a file, a contractor in a work shirt,
> an older seller, a young buyer. Each person looking in a different direction,
> visibly disagreeing. Overhead natural light, muted palette, documentary
> realism, 35mm, shallow depth of field. Candid, no eye contact with camera.
> No text, no signage, no logos. 3:2 landscape.

## `slide3.jpg` — the asset being valued

> Architectural photograph of a mid-rise residential apartment tower in Powai,
> Mumbai, shot from across the lake at golden hour. Clean modern facade,
> balconies, calm water in the foreground, soft warm light, slight haze.
> Professional real-estate photography, high detail, wide angle, no people.
> Muted natural colour grade. No text, no signage, no logos. 3:2 landscape.

## `slide4.jpg` — the evidence base

> High-altitude aerial photograph of a dense Indian city at dusk, rooftops and
> housing blocks stretching to the horizon, arterial roads lit with traffic,
> faint blue hour sky. Cool desaturated palette, crisp detail, drone
> perspective looking down at roughly 45 degrees. Documentary, no people
> visible, no text, no signage, no logos. 3:2 landscape.

## `slide5.jpg` — honest limits

> Minimalist architectural photograph of a single unfinished concrete building
> frame against an overcast white sky, scaffolding still attached, strong
> geometric lines, large areas of empty pale sky. Cold muted palette, high key,
> quiet and restrained composition with negative space on the right.
> Fine-art architectural photography. No people, no text, no signage, no logos.
> 3:2 landscape.

---

## If an image comes out wrong

Add to the end of the prompt: *"photorealistic, not an illustration, not a
render, not CGI, no watermark, no text anywhere in the frame."*
