# Ro-MIDI song library

The songs in this repo show up in the **Library** tab in Ro-MIDI. The game reads
`library.json`, a list that's rebuilt automatically every time a song is added,
changed or deleted. You never edit `library.json` yourself.

## Add a song

1. Open the **midis** folder on GitHub.
2. Click **Add file → Upload files** and drag the MIDI in.
3. Click **Commit changes**.

About a minute later the song list updates (the **Actions** tab shows it running),
and the song is in the game's Library a few minutes after that.

The song's name in the game is its file name, so name the file how you want it
shown (`Golden Hour.mid`, not `golden_hour_final_v3.mid`).

## Big songs (black MIDIs)

GitHub's website only takes files up to **25 MB**, and nothing over **100 MB** at all.
Put big MIDIs in a **.zip** (or .rar / .7z) first: black MIDIs shrink a lot, and the
game streams them through the decode server, which unzips them.
One MIDI per zip.

## Credits

Add a line to `credits.txt` for each song:

```
Golden Hour.mid = MBMS (CC BY-ND 4.0)
```

The file name must match exactly (including `.mid` / `.zip`). The credit shows under
the song's name in the game.

Only upload MIDIs you're allowed to share, and credit whoever made them.

## Remove a song

Open the file in **midis**, click the **⋯** menu → **Delete file** → **Commit changes**.
It disappears from the Library the same way.

## What the list records

For each song: name, credit, file size, note count, length, peak and average notes per
second, track count, the date it was added, and its download link. The game uses the
note count to decide whether to load a song directly or stream it.
