import { Gaara, GaaraError } from "gaara-sh";

const box = await new Gaara().create();
try {
  await box.files.write("note.txt", "hello from Gaara");
  console.log(await box.files.read("note.txt"));
  process.stdout.write((await box.run(["wc", "-c", "note.txt"])).stdout);
  await box.pause();
} catch (error) {
  if (error instanceof GaaraError) console.error(error.code, error.message);
  throw error;
} finally { await box.delete(); }
