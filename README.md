# Karikeep

## Put it online (Render)
1. Create a GitHub repository (private is fine) and upload these files, not the zip itself.
2. On render.com: New > Web Service > pick the repository. Language: Docker. Instance: Free.
3. Add an environment variable KARIKEEP_PASSWORD with a long password.
4. Deploy, then open the .onrender.com link. Any username works, plus your password.

## Limits
- The free service sleeps after 15 idle minutes and takes about a minute to wake.
- YouTube and Instagram often block cloud servers. A link that works at home may fail online.
- Keep it private. The platforms' terms generally don't allow this kind of service.
- View only is not airtight: technical users can still save what their browser plays.
- After a yt-dlp fix is released, use "Clear build cache & deploy" to update.

## Run at home
Install Python 3.10+, ffmpeg and Deno, then:

    pip install -r requirements.txt
    python app.py

Open http://127.0.0.1:5000
