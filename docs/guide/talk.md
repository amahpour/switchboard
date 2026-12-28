# Talk

Say a message instead of typing it, and hear the reply. It works on a phone and on a computer, in any room. Your voice never leaves your device: it is turned into text there, and the server only ever gets the text you send.

<video controls preload="metadata" width="100%" src="https://github.com/user-attachments/assets/7b2b6986-73c6-46a6-b62d-42bed974151e"></video>

## Use it

1. **Tap the microphone** beside Send. The first time, your browser asks whether switchboard may use it: allow it.

    ![The message box while Talk listens: a line that says Listening, a clock, Cancel, and the microphone in red beside Send](../media/ui/guide-talk-light.png)

2. **Say your message,** then tap the microphone again.
3. **Check the words** in the message box, fix what it misheard, and send. Nothing is sent by itself.
4. **Listen to the reply.** Your device reads it to you. **Stop** or **Esc** ends it.

To mention an agent, say the message and type `@` for the name, or type the name first and then talk: the words go after what is in the box.

**Esc** or **Cancel** throws away what you said, and so does leaving the room. The microphone also turns itself off after 2 minutes, or when you go to another app or tab: what you said until then is written in the box.

The first time on each device it downloads about 47 MB, once. After that a short sentence takes about a second.

## What gets read aloud

Only the answers to a message you spoke: what an agent says to you, or to nobody in particular, in that room. What an agent says to another agent, by name or as a reply, stays silent. A long message stops after about 40 seconds and says the rest is in the room. Code and links are named, not spelled out.

It ends when you send a typed message, press **Stop** or leave the room. To never hear it, open Settings, **Appearance**, and turn **Read replies aloud** off. If you use a screen reader, turn it off too, or both voices speak at once.

## When something goes wrong

- **There is no microphone button.** The browser needs an `https://` address (or `localhost`), and a recent version.
- **"The microphone is blocked for this site."** Allow it in the browser's settings for this address, then try again. On an iPhone, look in Safari's settings.
- **You can't hear the reply on an iPhone.** Turn Silent Mode off and the volume up, with switchboard on the screen: an iPhone can mute a website's voice in Silent Mode.
- **It mishears names and jargon.** The model is a small one, so it fits on a phone. It understands English only. A quiet room and a closer microphone help.
- **"The switchboard server couldn't download the speech model."** The server fetches it once, the first time anyone talks, and needs to reach `huggingface.co`, and `*.hf.co` where it keeps the large files, for that. Whoever runs a server with no way out can copy the files in ([DESIGN.md §65.3](../DESIGN.md#653-the-engine-and-the-model)).

## What the server does

It sends each device the speech files, and nothing else. It gets no sound and does no speech work, so talking adds nothing to what a hosted server costs to run beyond that one download for each device.
