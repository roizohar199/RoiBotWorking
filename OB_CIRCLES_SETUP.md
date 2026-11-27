# כיול והפעלה נפרדים: OB Circles v2

הפרופיל `ob-circles` מיועד לקובץ `אינדיקטוריםTRADING VIEW/OB_BOS_Inducement_Circles_v2.pine` שסופק. אותו מנוע כניסה והגנות חשבון משמש גם למשולשים. בוחרים את הפרופיל באמצעות `--indicator ob-circles` בכל פקודה; `--strategy` לבדו הוא תווית ליומן ואינו בוחר גלאי.

לפקודות העדכניות עם איפוס נעילה וזיהוי אוטומטי של PAPER / EVALUATION / PA ראו [פקודות ההפעלה](BOT_RUN_COMMANDS.md). הזיהוי האוטומטי הופעל בשני קובצי ההגדרות המקומיים; שינוי חשבון במהלך ריצה מחייב הפעלה מחדש.

## התנהגות הכניסה

- עיגול כתום `#FF9800` מעל הנר → SELL / SHORT.
- עיגול תכלת `#00E5FF` מתחת לנר → BUY / LONG.
- ה־Pine מציג עיגול לאחר סגירת נר מאשרת. הבוט דורש שני צילומים עוקבים של עיגול חדש, ללא המתנה נוספת של שלושה נרות.
- עיגולים קיימים נכללים ב־baseline בהפעלה. רק מועמד חדש באזור הנרות החיים יכול להיכנס; cooldown, איתותים סותרים, חשבון לא מאומת, פוזיציה ופקודות ממתינות ממשיכים לחסום.
- הבדיקה דורשת עיגול מלא וקומפקטי, בקוטר 6–40 פיקסלים. משולשים, מלבנים, טקסט ועיגולים חלולים נדחים. עיגולים חתוכים, מוסתרים או מחוברים עשויים להידחות; שנה zoom/הצגה ובדוק מחדש ב־TEST.
- הבוט משתמש במעקב חזותי. הוא אינו קורא את `signal_id` או את זמני הנרות שב־alert, ולכן אין כאן התחייבות למניעת כפילות לפי timestamp לאחר שינוי תצוגה/טעינה מחדש. אל תגלול או תשנה אינדיקטור בזמן RUN; עצור והפעל מחדש לאחר שינוי תצוגה.
- כניסה משתמשת בפריסט היציאה הקיים ב־TradingView, או במסלול הכרטיס אם הוא מוגדר. ערכי `Signal stop` ו־`Signal target` של ה־Pine אינם מועברים לפקודה. הבוט אינו מאמת את הפריסט או את מחיר המילוי.

## 1. הכנת הגרף

עצור מופע קודם של הבוט. הוסף את האינדיקטור שסופק לגרף שאליו הבוט קשור. הסתר אינדיקטורים נוספים שמציגים סמלים באותם צבעים באזור הסריקה. שמור על צבעי העיגולים וגודל `normal` המקוריים, נרות רגילים, אזור נרות חיים גלוי וכפתורי מסחר גלויים. הפאנל האפור `OB PROCESS` אינו איתות כניסה; גם `Last signal` אינו איתות חדש.

ה־Pine של OB אינו מגביל טיים־פריים. ב־09.11.2026 אומת בממשק כי OB Circles v2 נמצא ב־`Chart #1`, על `CME_MINI:NQZ2026` בדקה אחת, בעוד המשולשים נמצאים ב־`Chart #4` של שנייה. קשירת OB המקומית תוקנה בהתאם. ביצירה חדשה `init-ob` מעתיק תחילה את קשירת המשולשים; יש להתאים את `position_guard.chart_name`, `chart_description` ו־`chart_descriptions` בקובץ OB לגרף שמציג אותו בפועל. הבוט אינו מחליף אינדיקטור או טיים־פריים עבורך.

בחר חשבון מאושר, כמות 1, פריסט TP/SL מתאים והשאר Positions פתוח. אם ההגדרה משתמשת ב־One-click, השאר אותו במצב שהמסלול הקיים דורש. בזמן הכיול מרחפים ולוחצים F8 בלבד; אין ללחוץ על כפתורי BUY/SELL.

## 2. יצירת קובץ OB פעם אחת

ב־PowerShell, מתוך תיקיית הפרויקט:

```powershell
Set-Location 'C:\Roi Bot'
.\.venv312\Scripts\python.exe nq_triangle_bot.py init-ob
```

נוצר `nq_bot_config.ob-circles.json` מקומי ומוחרג מ־Git. מועתקים פרטי החשבון, קשירת הגרף, מצב הכרטיס, הכפתורים, הסריקה וה־cooldown הקיימים; צבעי האיתות מתאפסים ודורשים כיול. הרצה חוזרת אינה דורסת קובץ קיים. `nq_bot_config.json` של המשולשים נשאר נפרד.

נעילת המופע וקובץ מצב הפוזיציה משותפים לשני הפרופילים: לסריקה במקביל השתמש ב־`--indicator both` במופע אחד. אין להפעיל שני מופעי RUN נפרדים; החלפת פרופיל אינה עוקפת חסימת פוזיציה.

## 3. כיול צבעי העיגולים בלבד

אפשר להשתמש בעיגולים היסטוריים לצורך דגימת הצבע. אין צורך לחכות לעסקה חדשה בזמן הכיול.

```powershell
.\.venv312\Scripts\python.exe nq_triangle_bot.py calibrate-colors --indicator ob-circles
```

1. רחף במרכז עיגול כתום של SHORT ולחץ F8.
2. שחרר F8, רחף במרכז עיגול תכלת של LONG ולחץ שוב F8.

הכיוון והצבע נבדקים לפי גוון כתום ל־SELL ותכלת ל־BUY, בלי דרישה ל־RGB המדויק שבקוד Pine. דגימה אפורה, צבעים הפוכים או טווחי צבע חופפים אינם נשמרים. הגלאי משתמש בערכי הצבע שכוילו על המסך. כיול זה אינו משנה את אזור הסריקה או את הכפתורים.

בעקבות בחירת המשתמש, בפרופיל OB המקומי הועתקו צבעי הכיול הקיימים של המשולשים: SELL הוא `RGB(242,171,71)` ו־BUY הוא `RGB(96,195,215)`, עם סבילות 25. אין צורך לכייל שוב אם אלה גם הצבעים המוצגים בעיגולים; יש לבדוק זיהוי ב־TEST. שני קובצי ההגדרות נשארים עצמאיים, ושינוי עתידי במשולשים אינו מועתק אוטומטית ל־OB. אם התצוגה שונה, אפשר לבצע את כיול F8 שלעיל.

## 4. התאמת אזור וכפתורים לפי הצורך

אם משתמשים באותו גרף ובאותה פריסה, אפשר לשמור את הכפתורים והסריקה שהועתקו. עם `scan_bound_chart=true` הבוט עוקב אחר גבולות הגרף המאומת, ולכן אין צורך בכיול מלבן בגלל שינוי במחיר.

אם רוצים לבחור אזור סריקה ידני עבור OB בלבד:

```powershell
.\.venv312\Scripts\python.exe nq_triangle_bot.py calibrate-region --indicator ob-circles
```

סמן באמצעות שני F8 פינה שמאלית עליונה ופינה ימנית תחתונה של פס סביב הנרות האחרונים: רוחב 20–120 פיקסלים וגובה לפחות 100. כלול את העיגולים שמעל ומתחת לנרות והוצא את ציר המחיר, הכפתורים והפאנלים. פעולה זו מגדירה `scan_bound_chart=false` בקובץ OB בלבד. לחזרה לסריקה אוטומטית ערוך את הערך ל־`true` בקובץ OB.

אם הכפתורים עברו מקום:

```powershell
.\.venv312\Scripts\python.exe nq_triangle_bot.py calibrate-buttons --indicator ob-circles
```

רחף על BUY ולחץ F8, ולאחר מכן על SELL ולחץ F8. אין ללחוץ עם העכבר. למסלול כרטיס בלבד, אם פריסת הכרטיס השתנתה, השתמש גם ב־`calibrate-ticket --indicator ob-circles` ולאחר מכן `check-ticket --indicator ob-circles` לפי ההנחיות הקיימות.

## 5. אימות ללא עסקאות

```powershell
.\.venv312\Scripts\python.exe nq_triangle_bot.py check-position --indicator ob-circles
.\.venv312\Scripts\python.exe nq_triangle_bot.py test --indicator ob-circles --test-seconds 120
```

לבדיקה ללא מגבלת זמן השמט את `--test-seconds 120`; ESC עוצר. TEST אינו שולח לחיצות מסחר. יש לוודא:

- בהפעלה מוצגים `Indicator profile: ob-circles` ו־`Shape check: compact filled circle`.
- עיגולים קיימים אינם יוצרים איתות כניסה בהפעלה.
- מופיע בדיוק `BUY signal detected` אחד לעיגול תכלת חדש ו־`SELL signal detected` אחד לעיגול כתום חדש, כשהחשבון מאומת ופנוי. יש להמתין לאיתות חדש בכל כיוון; בדיקה שהסתיימה בלי איתות אינה מאמתת את הזיהוי.
- שורת `SCAN: visible ... circles` מונה את הנראה על המסך בלבד. היא אינה הוראת כניסה. אם מועמד נדחה, יש לבדוק את הודעת SKIP/חסימת החשבון ואת הצילום.
- צילומי baseline ומועמדים נשמרים תחת `nq_bot_diagnostics/ob-circles/`. היומנים תחת `nq_bot_logs/` מתויגים כברירת מחדל `ob-circles-v2`, וכוללים את הפרופיל בקונפיגורציית הריצה.

אם נשארת חסימה קודמת, בדוק את סיבתה. אפשר לבדוק איפוס מאומת ב־TEST באמצעות הוספת `--reset-position-lock`; הקובץ המשותף אינו משתנה ב־TEST. אין למחוק אותו כדי לעקוף חסימה.

## 6. הפעלת OB לאחר אימות הכיול

```powershell
.\.venv312\Scripts\python.exe nq_triangle_bot.py run --indicator ob-circles
```

RUN שולח לחיצות מסחר בחשבון המחובר. בדוק תחילה בחשבון דמו מאושר. ESC או Ctrl+C עוצרים את הבוט; הם אינם סוגרים פוזיציה אצל הברוקר. אם נדרש איפוס נעילה, `--reset-position-lock` במסלול RUN מבצע את האימות הקיים של שלוש קריאות עצמאיות: חשבון מתאים, ללא פוזיציה/פקודות וכמות 1.

## חזרה למשולשים

עצור את OB והפעל את הפקודה הרגילה, ללא `--indicator ob-circles`:

```powershell
.\.venv312\Scripts\python.exe nq_triangle_bot.py run --strategy 1sec-after-3bars
```

הפקודה משתמשת שוב בקובץ ובגלאי המשולשים. יש להתאים גם את האינדיקטור שמוצג בגרף; הבוט אינו מתקין או מחליף אינדיקטורים בעצמו.

## סריקת משולשים ועיגולי OB במקביל

המצב המשולב משתמש בשני קובצי הכיול הקיימים ובשני מעקבי איתות עצמאיים, בתוך לולאת סריקה אחת. אין צורך להחליף את האינדיקטורים או להפעיל שני תהליכים. הסריקות מבוצעות בזו אחר זו בכל מחזור קצר, והבוט עוקב אחרי שני הגרפים לאורך הריצה.

```powershell
# בדיקה בלבד, בלי לחיצות מסחר
.\.venv312\Scripts\python.exe nq_triangle_bot.py test --indicator both --test-seconds 120

# הפעלה לאחר אימות הזיהוי בחשבון דמו מאושר
.\.venv312\Scripts\python.exe nq_triangle_bot.py run --indicator both
```

- משולשים: `Chart #4`, גרף שנייה, `nq_bot_config.json`.
- OB: `Chart #1`, גרף דקה של החוזה המאומת, `nq_bot_config.ob-circles.json`.
- שתי הפריסות חייבות להציג סימבולים המאושרים גם בגרף הביצוע, באותו חלון, עמוד וחשבונות מורשים. קשירה כפולה לאותו גרף נדחית בהפעלה.
- הביצוע עבור שני המקורות משתמש בכפתורי המסחר ובפריסט של גרף המשולשים המאומת (`Chart #4`). האינדיקטור שבגרף הדקה מספק איתות בלבד. כמות הכניסה נשארת 1 והנעילה מגינה על החשבון כולו.
- ה־cooldown משותף, באורך הגדול מבין ערכי שני הפרופילים. איתות שנחסם נצרך ואינו נשמר לכניסה מאוחרת.
- אם באותו מחזור מתקבלים איתותים חדשים באותו כיוון, מתבצעת לכל היותר כניסה אחת; מקור המשולשים מקבל קדימות. אם הכיוונים מנוגדים, שניהם נדחים.
- כל גרף עובר אימות נפרד של שם, סימבול, טיים־פריים ובעלות החלון באזור הסריקה. בכניסה נבדק שוב שגם גרף המקור נשאר מאומת ובאותם גבולות.
- שמור את שני הגרפים ואת כפתורי הביצוע גלויים, ללא חלונות PowerShell, ChatGPT או חלונות אחרים מעליהם. מקור מכוסה או לא מאומת מציג `WAIT SCAN [ob-circles]` או `[triangles]`; הוא אינו מועתק לגרף השני. שחרור הכיסוי מתחיל baseline חדש, בלי לסחור בעיגולים/משולשים שנצברו בזמן ההסתרה.
- הפלט והיומן מזהים כל מקור בנפרד: `SCAN: [triangles] ...` ו־`SCAN: [ob-circles] ...`. יומן הריצה המשולבת מתויג כברירת מחדל `triangles-and-ob`.
- הכיול נותר נפרד: השתמש בפקודות הכיול הרגילות למשולשים וב־`--indicator ob-circles` לעיגולים. `both` מיועד רק ל־RUN/TEST.

## בדיקות שבוצעו בעת ההוספה

הפקודות הורצו מתוך `C:\Roi Bot` עם סביבת Python המקומית:

```powershell
# לפני השינוי: 233 עברו מתוך 234
.\.venv312\Scripts\python.exe -m unittest discover -s tests -b -q

# לאחר תיקון הגלאי והודעת הכיול: כל 17 בדיקות OB עברו
.\.venv312\Scripts\python.exe -m unittest discover -s tests -p test_ob_circles.py -b -q

# לאחר ההוספה: 250 עברו מתוך 251
.\.venv312\Scripts\python.exe -m unittest discover -s tests -b -q

# בדיקת תחביר Python: עברה
.\.venv312\Scripts\python.exe -m py_compile nq_triangle_bot.py signal_tracker.py bot_journal.py tests/test_ob_circles.py

# פקודות הפרופיל מופיעות בעזרה: עבר
.\.venv312\Scripts\python.exe nq_triangle_bot.py --help

# קובץ OB מקומי נוצר; צבעים ממתינים לכיול
.\.venv312\Scripts\python.exe nq_triangle_bot.py init-ob

# אימות חסימה לפני כיול: עצר על צבע חסר לפני גישה למסך, כצפוי
.\.venv312\Scripts\python.exe nq_triangle_bot.py test --indicator ob-circles --test-seconds 1

# קובץ ההגדרות החדש מוחרג מ-Git: עבר
git check-ignore nq_bot_config.ob-circles.json

# בדיקת whitespace בקבצים הקיימים ששונו במסגרת OB: עברה
git diff --check -- .gitignore README.md nq_triangle_bot.py signal_tracker.py bot_journal.py
```

הכשל היחיד בחבילה המלאה הוא `test_regime_policy.RegimePolicyTests.test_builds_separate_reproducible_variants_and_relative_exits`: אי־התאמה קיימת בכותרת קובץ Pine של 5sec מול התבנית, שנצפתה גם לפני השינוי. בדיקת `git diff --check` כללית מצאה גם רווחים בסוף שורה ובסוף הקובץ בשינויים המקומיים הקיימים ב־`פקודת הפעלת הבוט.txt`; קובץ זה לא נערך במסגרת OB.

אומתה זהות SHA-256 בין קובץ ה־Pine שהועתק למאגר לבין הקובץ שסופק ב־Downloads. אחרי יצירת פרופיל OB אומת גם שקובץ הגדרות המשולשים וקובץ מצב הפוזיציה נשארו זהים בתוכנם. לא נמצאו פקודות lint/typecheck/build מוגדרות בפרויקט; הן לא הורצו. בדיקות הגלאי והכניסה משתמשות בפריימים מלאכותיים ובתחליפים לקלט שולחני. לא בוצעו כיול F8, קומפילציית Pine ב־TradingView או עסקת אימות.

הקבצים ששונו: `nq_triangle_bot.py`, `signal_tracker.py`, `bot_journal.py`, `README.md`, `.gitignore`. נוספו `tests/test_ob_circles.py`, קובץ ההנחיות הזה והעתק ללא שינוי של `אינדיקטוריםTRADING VIEW/OB_BOS_Inducement_Circles_v2.pine`; נוצר גם `nq_bot_config.ob-circles.json` מקומי. השינויים המקומיים שהיו קיימים נשמרו. לא בוצעו commit או push.

### תיקון התאמת צבעי הכיול

לאחר דיווח על דחיית הצבעים המוצגים הוחלפה הדרישה ל־RGB קשיח בבדיקת גוון וכיוון. שונו `nq_triangle_bot.py`, `tests/test_ob_circles.py` וקובץ ההנחיות הזה. לפי בקשת המשתמש הועתקו רק צבעי SELL/BUY והסבילות מקובץ המשולשים לקובץ OB המקומי. אומת ששאר שדות OB, קובץ המשולשים ומצב הפוזיציה נשמרו ללא שינוי.

הורצו שוב:

```powershell
# 19/19 בדיקות OB עברו, כולל צבעי המשולשים והדגימות מצילום המסך
.\.venv312\Scripts\python.exe -m unittest discover -s tests -p test_ob_circles.py -b -q
# 252/253 עברו; אותו כשל 5sec קיים
.\.venv312\Scripts\python.exe -m unittest discover -s tests -b -q
# עבר
.\.venv312\Scripts\python.exe -m py_compile nq_triangle_bot.py tests/test_ob_circles.py
# עבר בקבצי הקוד הנעקבים; שאר הקבצים החדשים אינם נכללים ב-git diff
git diff --check -- nq_triangle_bot.py tests/test_ob_circles.py OB_CIRCLES_SETUP.md
```

לא הופעל TEST על שולחן העבודה לאחר העתקת הצבעים, ולא נשלחו פקודות מסחר. נדרש לוודא את זיהוי העיגולים החדשים בגרף בפועל באמצעות הפקודה שבשלב 5.

### תיקון קשירת הגרף והוספת המצב המשולב

בבדיקת פיקסלים של הצילום שהמשתמש סיפק, עיגול BUY זוהה במרכז `(250,161)` ובגודל 25×25 פיקסלים. צילום ה־baseline מהבוט הראה שנסרק דווקא גרף המשולשים. בממשק TradingView אומת מיקום אינדיקטור OB בגרף הראשון ובטיים־פריים של דקה. תוקנו רק שדות הקשירה של OB; צבעיו, שאר הגדרותיו, קובץ המשולשים וקובץ מצב הפוזיציה נשמרו.

נוספה תמיכה ב־`--indicator both` באותה לולאת כניסה. שונו `nq_triangle_bot.py`, `position_guard.py`, `README.md`, קובץ ההנחיות הזה ו־`tests/fixtures/README.md`; נוספו `tests/test_dual_chart_scanning.py` ו־`tests/fixtures/ob_long_circle.npz`. המקור המצולם נשמר כ־fixture לבדיקה ללא מידע חשבון. בדיקות הקוד משתמשות בנתונים מלאכותיים ובקלט שולחני מדומה.

הורצו:

```powershell
# כל 14 בדיקות שני הגרפים עברו
.\.venv312\Scripts\python.exe -m unittest discover -s tests -p test_dual_chart_scanning.py -b -q
# 266/267 עברו; אותו כשל כותרת 5sec קיים
.\.venv312\Scripts\python.exe -m unittest discover -s tests -b -q
# בדיקת תחביר עברה
.\.venv312\Scripts\python.exe -m py_compile nq_triangle_bot.py position_guard.py tests/test_dual_chart_scanning.py
# בדיקת whitespace בקוד הנעקב עברה
git diff --check -- nq_triangle_bot.py position_guard.py
# בדיקת עזרה עברה
.\.venv312\Scripts\python.exe nq_triangle_bot.py --help
# TEST אמיתי ללא עסקאות, הסתיים בקוד 0
.\.venv312\Scripts\python.exe nq_triangle_bot.py test --indicator both --test-seconds 15
```

ב־TEST האמיתי זוהו משולשים בגרף הרביעי (7 BUY ו־4 SELL בתחילה, ובהמשך 8 BUY). לגרף OB זוהתה הסתרה על ידי חלון אחר והוא נחסם במפורש, בלי לפגוע בסריקת המשולשים. לכן טרם הושלם אימות איתות OB חדש מתוך הגרף החי לאחר הסרת ההסתרה. הפלט המלא נשמר מקומית ב־`nq_bot_diagnostics/ob-circles/combined-smoke.txt`. קובץ מצב הפוזיציה אומת כזהה לפני ואחרי ה־TEST. לא הופעל RUN ולא נשלחו לחיצות מסחר. לא בוצעו commit/push; לא נוספו פקודות lint/typecheck/build לפרויקט.
