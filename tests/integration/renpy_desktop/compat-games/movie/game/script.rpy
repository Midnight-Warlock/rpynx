# A real movie loop: frames flow through get_movie_texture, so the texture
# trace (rsl_diag movie lines) lands in python.txt and RSL_RESULT carries the
# counters. The video fault's texture-lifecycle diagnostics ride on this.

image clip = Movie(play="vid.webm")

label start:
    return

label splashscreen:
    $ renpy.music.play("vid.webm", channel="movie", loop=True)
    $ renpy.show("clip")
    $ renpy.pause(8.0)
    python:
        import os, rsl_diag
        with open(os.environ["RSL_RESULT"], "w") as f:
            f.write("movie frames=%d switches=%d\n" % (rsl_diag.movie_frames(), rsl_diag.movie_switches()))
        renpy.quit()
