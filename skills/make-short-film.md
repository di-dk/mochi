name: make-short-film
description: Direct a short film: storyboard, ComfyUI shots, narration, captions, music and joins in ONE make_movie call

Use for a film, short movie, trailer or story told in several shots. One clip or a quick vertical short: use comfy_video or
make-video instead. Editing the user's own clips: join_clips, media_convert, mix_audio.

RULES
- ONE make_movie call makes the whole film. Never render shots one by one with comfy_video. If it says ERROR, tell the user
  what failed, then call make_movie again with the SAME storyboard: finished shots are kept, only the rest renders.
- Be honest about size: each shot is 1-5 s at 640x368 (landscape) or 368x640 (portrait), about 1.5 min of GPU time. A
  one-minute film is about 20 shots, roughly half an hour. Say so before starting. Max 30 shots per call: for a longer
  film make it in parts (acts) and join the parts with join_clips.
- No generated music or sound effects exist yet. Music only if the user gives an audio file (music=path).

STEPS
1. If the idea is vague, ask ONE question (who, where, mood, how long), then go.
2. Fix the look first. Write one CHARACTER line and one SETTING line (age, clothes, colours, time of day, weather).
   Copy them word for word into every shot prompt that shows them: that is what keeps the film consistent.
3. Shot list: 1 title card, then 5-20 shots, each a single action, ending with a card for the end or credits.
   Prompt = ONE sentence: subject + action + place + light + camera (push in, pan, handheld, wide, close-up).
   Describe only what is seen. No names of real people, no text in the picture (put words in caption).
4. Flow: continue=true when the action carries on from the shot before (same place, same character, next
   movement). It starts from that shot's last frame. A new place or a time jump is a new shot without continue.
5. Narration: 1-2 short sentences, about 2.5 words per second of the shot. Longer holds the last frame (the tool warns:
   split that shot in two). Skip narration for silent beats. caption = 2-6 words on screen.
6. transition: cut for action, fade or dissolve for time passing, fadeblack between acts. Default cut.
7. Call make_movie(title, shots, size, transition, ...). narrate and captions default to on; set false to turn off.
8. When it says DONE: look at the attached frame once, then tell the user the path, length and shot count. Offer changes.

EDITING AN EXISTING FILM
- list_movies shows the films; list_movies(slug=<folder>) shows the storyboard. Change only the shots the user
  mentions and call make_movie again with the same title: unchanged shots are reused, so it is fast. Changing a shot
  also redoes the shots after it that use continue.
- To add the user's own footage: a shot with clip=<path> (optional start, end). A card=<text> shot is a title card.
- A different voice-over or music on a finished video: mix_audio. A reference picture of a character from a clip:
  extract_frame(video, output, at=last|first|seconds), then use it as image= in a shot to animate it.

Shape (fill in <...> from the user's story, never copy words from this recipe):
make_movie(title=<title>, size=landscape, transition=fade, shots=[
 {card: <title>, seconds: 2},
 {prompt: <CHARACTER> <action> in <SETTING>, <light>, <camera>, seconds: 3, narration: <line>, caption: <words>},
 {prompt: <CHARACTER> <next movement>, seconds: 3, continue: true},
 {card: <the end>, seconds: 2}])
<!-- requires: make_movie -->
