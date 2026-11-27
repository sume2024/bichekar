# IreenTV Smart IPTV Stream Verifier

এটি GitHub Actions-এ চলা একটি স্বয়ংক্রিয় M3U/M3U8 যাচাই ব্যবস্থা। মোবাইল বন্ধ থাকলেও GitHub-এর সার্ভারে workflow চলবে।

## কী করে
- `sources.json`-এ দেওয়া অনুমোদিত Playlist URL থেকে চ্যানেল পড়ে।
- প্রতিটি channel URL-এর HTTP response ও HLS playlist পরীক্ষা করে।
- HLS media segment-এর ছোট নমুনা পরীক্ষা করে।
- ফলাফল `WORKING`, `UNSTABLE`, `OFFLINE` হিসেবে ভাগ করে।
- `output/` ফোল্ডারে M3U ও JSON রিপোর্ট তৈরি করে।
- পরিবর্তন থাকলে GitHub-এ commit/push করে।
- প্রতি ১৫ মিনিটে scheduled run; চাইলে Actions থেকে হাতে চালানো যায়।

> গুরুত্বপূর্ণ: এটি point-in-time check। কোনো URL ভবিষ্যতে সচল থাকবে—এমন নিশ্চয়তা দেয় না। HTTP 200 পেলেই ভিডিও playback নিশ্চিত হয় না। এই সংস্করণ HLS playlist ও segment sample পরীক্ষা করে; FFmpeg দিয়ে পূর্ণ playback/decode পরীক্ষা করে না।

## মোবাইল দিয়ে নতুন Repository সেটআপ

1. Chrome-এ `https://github.com/new` খুলে GitHub-এ লগইন করুন।
2. Repository name দিন: `IreenTV-Smart-Stream-Verifier`
3. Public বা Private নির্বাচন করুন। Private ব্যবহার করা যেতে পারে।
4. **Add a README file** টিক দিন এবং **Create repository** চাপুন।
5. ZIP ফাইল Extract করুন। ফোনে Files by Google বা আপনার ZIP manager ব্যবহার করতে পারেন।
6. Extract করা ফাইলগুলো repository-তে আপলোড করুন। GitHub ওয়েবসাইটে **Add file → Upload files** ব্যবহার করুন। `.github/workflows/auto_verify.yml`-এর মতো hidden folder ঠিকভাবে আপলোড না হলে GitHub-এর **Add file → Create new file** দিয়ে path-সহ ফাইল তৈরি করুন।
7. `sources.json` খুলে `example.com` URL-গুলো আপনার অনুমোদিত playlist URL দিয়ে বদলান। Region অবশ্যই `BD` অথবা `International` লিখুন।
8. Commit changes করুন।
9. Repository-এর **Actions** ট্যাবে যান। প্রথমবার workflow চালানোর জন্য **IreenTV Stream Verification → Run workflow** চাপুন।
10. Run শেষ হলে repository-র `output/` ফোল্ডারে রিপোর্ট ও Playlist দেখুন।

## sources.json উদাহরণ

```json
{
  "sources": [
    {
      "name": "My BD Playlist",
      "region": "BD",
      "url": "https://your-domain.example/bangladesh.m3u"
    },
    {
      "name": "My International Playlist",
      "region": "International",
      "url": "https://your-domain.example/world.m3u"
    }
  ]
}
```

একাধিক source যোগ করতে `sources` array-তে আরও object যোগ করুন। JSON-এ প্রতিটি object-এর মাঝে comma ঠিক রাখতে হবে।

## Output files

- `output/working.m3u` — OFFLINE হিসেবে নিশ্চিত না হওয়া সব চ্যানেল; UNSTABLE-ও সাময়িক সমস্যার কারণে বাদ দেওয়া হয় না
- `output/unstable.m3u` — playlist পাওয়া গেছে, কিন্তু segment/variant সমস্যা
- `output/offline.m3u` — fetch/response ব্যর্থ
- `output/bd_working.m3u` — BD Working
- `output/international_working.m3u` — International Working
- `output/verification_report.json` — প্রতিটি URL-এর বিস্তারিত ফলাফল

## GitHub Actions permission

Workflow-এ `permissions: contents: write` দেওয়া আছে। Repository Settings → Actions → General-এ workflow permissions-এ read/write অনুমতি বাধা দেওয়া থাকলে সেটি ঠিক করুন। Organization policy থাকলে administrator-এর অনুমতি লাগতে পারে।

## সীমাবদ্ধতা ও নিরাপত্তা

- শুধু নিজের বা ব্যবহারের অনুমতি আছে এমন stream পরীক্ষা করুন।
- DRM, login, cookies, short-lived token, geo-restriction বা ISP restriction থাকলে GitHub runner-এ পরীক্ষা ব্যর্থ হতে পারে।
- HLS `.m3u8`-এর পাশাপাশি বাইরের `.m3u` index playlist-ও পড়তে পারে; তবে output-এ channel URL যাচাই করা হয়।
- DASH `.mpd`, RTMP, UDP, multicast, DRM decryption বা protected stream bypass এই সংস্করণে নেই।
- প্রতি ১৫ মিনিটে workflow schedule করা হলেও GitHub কখনো queue/load-এর কারণে দেরি করতে পারে।
- বড় playlist হলে GitHub Actions execution time এবং source server rate limit বিবেচনা করুন।


## Original playlist formatting

`output/working.m3u`-এ source playlist-এর header এবং প্রতিটি retained channel-এর সম্পূর্ণ original entry block হুবহু রাখা হয়। Channel name, logo, group, tvg-id, order এবং metadata rewrite করা হয় না। কেবল `OFFLINE` হিসেবে চিহ্নিত entry বাদ যায়। `UNSTABLE` entry-গুলো ভুলবশত বাদ না পড়ার জন্য working output-এ রাখা হয় এবং আলাদা `unstable.m3u`-তেও রিপোর্ট করা হয়।

## অতিরিক্ত স্ট্রিম যাচাই (Web / M3U8 / TS / OTT)

এই সংস্করণে URL-এর ধরন অনুযায়ী আলাদা পরীক্ষা হয়:

- **M3U8/HLS:** playlist, master playlist-এর variant এবং অল্প কয়েকটি media segment পরীক্ষা করে।
- **TS:** `.ts` URL-এ binary response ও MPEG-TS sync byte pattern পরীক্ষা করে।
- **Web page:** পেজটি খোলে কি না দেখে; HTML page পাওয়া মানেই ভিডিও চলছে বলে ধরে না। এমন URL `UNSTABLE` হিসেবে থাকবে।
- **OTT/Proxy:** OTT endpoint যদি HLS playlist বা TS media দেয়, সেই অনুযায়ী পরীক্ষা হয়। প্রক্সি/redirect URL-ও follow করা হয়।
- **M3U headers:** `|User-Agent=...&Referer=...&Origin=...` ধরনের option থাকলে request-এ প্রয়োগ করা হয়; মূল M3U entry অপরিবর্তিত থাকে।

**গুরুত্বপূর্ণ:** 401/403, timeout, 429, server error, geo restriction বা মেয়াদোত্তীর্ণ token-কে সরাসরি Offline ধরা হয় না; এগুলো `UNSTABLE` হয়। কেবল retry-এর পর HTTP 404/410 পাওয়া গেলে Offline ধরা হয়। DRM, login/cookie challenge বা provider-এর নিজস্ব app-only authorization থাকলে GitHub Actions থেকে প্রকৃত playback নিশ্চিত করা সম্ভব নাও হতে পারে। এই checker DRM bypass করে না।

`working.m3u`-তে `OFFLINE` ছাড়া সব entry রাখা হয়, তাই `UNSTABLE` entry-ও বাদ যায় না। `verification_report.json`-এ `detected_type`, HTTP status, content type এবং বিস্তারিত কারণ দেখা যাবে।


## চ্যানেল কাউন্ট স্ট্যাটাস

প্রতিবার GitHub Actions রান হলে `output/status.txt` এবং Actions-এর **Summary** অংশে চ্যানেলের হিসাব দেখা যাবে:

- **Confirmed working channels:** যেসব চ্যানেল পরীক্ষায় `WORKING` হয়েছে।
- **Total entries in working.m3u:** `working.m3u`-তে থাকা মোট এন্ট্রি; এতে `WORKING` এবং সাময়িকভাবে `UNSTABLE`—দুটিই থাকে।
- **Unstable channels:** যেগুলোকে নিশ্চিতভাবে কাজ করছে বলা যায়নি, তবে সাময়িক সমস্যা হতে পারে বলে `working.m3u` থেকে বাদ দেওয়া হয় না।
- **Offline channels removed:** যেগুলো নিশ্চিত 404/410 হিসেবে শনাক্ত হয়েছে এবং `working.m3u` থেকে বাদ গেছে।

GitHub repository-তে **Actions → সর্বশেষ IreenTV Stream Verification রান → Summary** খুললেই এই স্ট্যাটাস দেখা যাবে।
