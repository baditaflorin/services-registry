# Calm design — rules for every page a person looks at

Applies to every dashboard, admin page, tool page and report in the fleet. The reader it is written for is tired, easily overloaded and
interrupted often. A page that is calm for them is calm for everyone.

## The rules

1. **Say the state first, in one sentence.** "Nothing needs you" or "1 session is stopped and needs your answer". The first thing on the page
   answers "do I have to do something?".
2. **Show one thing to do at a time.** One prominent button per view. Say how many come after it in words, never as a wall of cards.
3. **Hide details until they are relevant.** Everything that can wait sits behind one line ("Show the rest"), closed when the page opens. One such
   line per view, not several.
4. **Never mix what needs an answer with what is only to read.** Each kind has its own place, and one mark (icon, colour and words together) that
   is the same on every screen. Colour alone never carries a meaning.
5. **An empty state is a good state.** Say so, and show nothing else. Do not fill it with history, tips or numbers.
6. **Filters are closed, and live inside the list they filter.** What is chosen shows in the closed line and is part of the address.
7. **Lists start short.** About seven rows, then "Show more". A row has a name, one line, and one line of facts.
8. **Numbers are not decoration.** A count is shown where it helps to choose, small and grey. No red badge for something optional.
9. **Nothing moves, jumps or appears by itself.** New things wait for a pause. A refresh keeps what the person opened, typed and focused. Reduced
   motion is respected.
10. **Same place, same words.** A control keeps its position and its name on every screen. Plain verbs on buttons, no jargon, no blame.
11. **Everything can be undone, or asks first.** "Put away" has Undo; only what cannot be undone gets a question.
12. **Breaks are part of the design.** A page that hands out work offers "Not now" beside "Do it".

Keep the basics: text contrast of at least 4.5:1, targets of at least 44 by 44 px on touch, light and dark by the system setting, works at 390 px wide,
works with a keyboard.

## Before a page ships

- Look at it with **real amounts of data** (70 items, not 3), in the empty state, in light and dark, wide and narrow.
- Ask of the first screen: what is it telling me to do? If the answer takes more than one sentence, move something behind the line.
- Take away everything that has not earned its place, then look again.

A worked example is "Waiting for you" in `hub_scrapetheworld_org` (`web/src/waiting.ts`): one sentence, one card, one "Show the rest".

## The Apple design skill

For building or reviewing a page, agents use [apple-design-skill](https://github.com/dickwu/apple-design-skill) (MIT) with these rules on top. Where
they differ, these rules and the page's own design tokens win: the fleet does not imitate Apple's look, it follows the principles.

It is third-party text that an agent follows, so it is **pinned** and updated on purpose, after reading the difference. Read and pinned on 2026-12-22:
`02b776f57c250915d250a502061297ae8898080a`. Install only the `plugin/skills/apple-design` folder, which holds text and no scripts:

```bash
PIN=02b776f57c250915d250a502061297ae8898080a
TMP=$(mktemp -d) && git -C "$TMP" init -q &&
  git -C "$TMP" fetch -q --depth 1 https://github.com/dickwu/apple-design-skill "$PIN" &&
  git -C "$TMP" checkout -q FETCH_HEAD &&
  mkdir -p ~/.claude/skills && cp -R "$TMP/plugin/skills/apple-design" ~/.claude/skills/
```
