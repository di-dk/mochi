name: make-short-film
description: Make a film in two steps: plan_movie (style, cast, scenes, shots), then make_movie builds every shot

Use for a film, a story, a trailer or ANY video longer than 5 seconds ("a minute", "several scenes"). comfy_video makes ONE
5 s clip only: never use it for a long video. Quick vertical short with a voice: make-video. User's own clips: join_clips.

STEP 1: PLAN. Call plan_movie before any video exists.
- style: ONE art style for the whole film in the user's words (e.g. their medium, look, colours, mood). The tool adds it to
  every shot, so you never have to repeat it.
- characters: each with a name and a FIXED look (age, hair, face, clothes, colours). The tool pastes it into every shot they
  are in. Same look = same character. Max 3 or 4 characters.
- scenes: 2-6 scenes that tell a story with a start, a middle and an end. Each has a setting (place, time, light, weather)
  and 3-6 shots. One shot = ONE action we can see (who does what), plus camera (wide, close-up, push in, pan, low angle).
  Vary the camera. Describe only what is seen: no thoughts, no text in the picture, no real people's names.
- Length: a shot is at most 5 s, so a film of N seconds needs about N/5 shots of seconds=5. One minute = 12 shots. The
  tool refuses a plan that is too short for what the user asked: add shots, do not shorten the film.
- narration: 1-2 short sentences per shot (about 2.5 words per second), or none for quiet beats. caption: 2-6 words.
- A shot after the first in a scene continues from the shot before by default (smooth action). Set continue=false for a
  cut to a new view of the same place.

STEP 2: BUILD. Tell the user the plan in 2-3 lines, then call make_movie(title=<same title>) with NO shots. It renders every
shot one after another (about 1.5 min each: say so), speaks the narration, adds captions and a title and end card, joins
everything and files it in workspace/movies/<title>/. Never render shots one by one yourself.
- ERROR in the middle: tell the user what failed, then call make_movie(title) again: finished shots are kept.
- DONE: look at the attached frame once, then tell the user the path, length and shot count. Offer changes.

CHANGING A FILM
- list_movies(slug=<folder>) shows the plan. Change only what the user asks (a scene, a shot, the style, a look), call
  plan_movie again with the same title, then make_movie(title). Unchanged shots are reused, so it is fast.
- Their own footage: make_movie(title, shots=[{clip: <path>}, ...]) or join_clips. Voice-over or music on a finished
  video: mix_audio. A reference picture from a clip: extract_frame, then image= in a shot.
- No generated music exists: music only if the user gives an audio file (music=path).
<!-- requires: plan_movie, make_movie -->
