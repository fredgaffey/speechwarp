// stretch IN.wav OUT.wav SPEED [SPEED2 OUT2 ...]: speeds up 16-bit mono WAV with the app's time-stretcher (Sonic).
using AudioPlayer;

if (args.Length < 3) { Console.Error.WriteLine("stretch IN.wav OUT.wav SPEED [OUT2 SPEED2 ...]"); return 1; }
var (samples, rate) = ReadWav(args[0]);
for (var i = 1; i + 1 < args.Length; i += 2)
{
    var speed = float.Parse(args[i + 1], System.Globalization.CultureInfo.InvariantCulture);
    using var stretcher = new SonicTimeStretcher(rate, 1) { Speed = speed };
    var output = new List<float>();
    var chunk = new float[16384];
    for (var at = 0; at < samples.Length; at += 4096)
    {
        stretcher.Write(samples.AsSpan(at, Math.Min(4096, samples.Length - at)));
        int n; while ((n = stretcher.Read(chunk)) > 0) output.AddRange(chunk.AsSpan(0, n));
    }
    stretcher.Flush();
    int rest; while ((rest = stretcher.Read(chunk)) > 0) output.AddRange(chunk.AsSpan(0, rest));
    WriteWav(args[i], output.ToArray(), rate);
}
return 0;

static (float[], int) ReadWav(string path)
{
    var bytes = File.ReadAllBytes(path);
    var rate = BitConverter.ToInt32(bytes, 24);
    var channels = BitConverter.ToInt16(bytes, 22);
    var at = 12;
    while (System.Text.Encoding.ASCII.GetString(bytes, at, 4) != "data") at += 8 + BitConverter.ToInt32(bytes, at + 4);
    var length = BitConverter.ToInt32(bytes, at + 4) / 2 / channels;
    var samples = new float[length];
    for (var i = 0; i < length; i++)
    {
        float sum = 0;
        for (var c = 0; c < channels; c++) sum += BitConverter.ToInt16(bytes, at + 8 + (i * channels + c) * 2) / 32768f;
        samples[i] = sum / channels;
    }
    return (samples, rate);
}

static void WriteWav(string path, float[] mono, int rate)
{
    using var file = new BinaryWriter(File.Create(path));
    file.Write("RIFF"u8); file.Write(36 + mono.Length * 2); file.Write("WAVEfmt "u8); file.Write(16);
    file.Write((short)1); file.Write((short)1); file.Write(rate); file.Write(rate * 2); file.Write((short)2); file.Write((short)16);
    file.Write("data"u8); file.Write(mono.Length * 2);
    foreach (var s in mono) file.Write((short)Math.Clamp(s * 32767f, -32768f, 32767f));
}
