from gaara_sh import Gaara, GaaraError
box = Gaara().create()
try:
    box.files.write("note.txt", "hello from Gaara")
    print(box.files.read("note.txt"))
    print(box.run(["wc", "-c", "note.txt"])["stdout"], end="")
    box.pause()
except GaaraError as error:
    print(error.code, error.message)
    raise
finally:
    box.delete()
