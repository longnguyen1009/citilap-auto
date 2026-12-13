// Windows built-in OCR for a bounded batch of base64 encoded images on stdin.
using System;
using Windows.Storage.Streams;
using Windows.Foundation;
using System.Text;
using Windows.Globalization;
using Windows.Graphics.Imaging;
using Windows.Media.Ocr;

class CitiLapOcr {
    static T Wait<T>(IAsyncOperation<T> op) {
        while (op.Status == AsyncStatus.Started) System.Threading.Thread.Sleep(5);
        return op.GetResults();
    }
    static void Main() {
        var engine = OcrEngine.TryCreateFromLanguage(new Language("en-US"))
                  ?? OcrEngine.TryCreateFromUserProfileLanguages();
        if (engine == null) Environment.Exit(2);
        string line;
        while ((line = Console.ReadLine()) != null) {
            try {
                using (var stream = new InMemoryRandomAccessStream()) {
                    using (var writer = new DataWriter(stream)) {
                        writer.WriteBytes(Convert.FromBase64String(line));
                        Wait<uint>(writer.StoreAsync());
                        writer.DetachStream();
                    }
                    stream.Seek(0);
                    var decoder = Wait(BitmapDecoder.CreateAsync(stream));
                    using (var bitmap = Wait(decoder.GetSoftwareBitmapAsync())) {
                        var result = Wait(engine.RecognizeAsync(bitmap));
                        Console.WriteLine(Convert.ToBase64String(Encoding.UTF8.GetBytes(result.Text)));
                    }
                }
            } catch (Exception) { Console.WriteLine(""); }
        }
    }
}
