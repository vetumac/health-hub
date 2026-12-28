"""Тексты открытых страниц: описание, политика конфиденциальности и условия. Их требует Google.

Политика описывает то, что сервер делает на самом деле. Меняется хранение или доступ — меняется и текст.
"""

LINKS = '<p><a href="/">Health Hub</a> · <a href="/privacy">Конфиденциальность</a> · <a href="/terms">Условия</a></p>'
UPDATED = "28.12.2026"

HOME = """
<p>Health Hub ведёт дневник питания и считает, сколько калорий, белков, жиров и углеводов ещё можно съесть сегодня.
Это личный некоммерческий сервер для семьи и друзей владельца. Войти могут только приглашённые.</p>
<h2>Что он умеет</h2>
<ul>
<li>Записывает еду. Вы описываете её в чате, например в Claude, ChatGPT или Gemini, или присылаете фото, а
сервер сохраняет готовые числа.</li>
<li>Помнит ваши постоянные блюда и то, что вы приготовили: порцию можно записать по названию и весу.</li>
<li>Показывает, каких витаминов и минералов хватает, а каких мало, с учётом еды и добавок.</li>
<li>Считает дефицит или профицит калорий по цели, которую вы задали.</li>
<li>Ведёт детский профиль: родитель задаёт ребёнку норму и видит, что он съел и сколько осталось.</li>
<li>По желанию читает ваши данные Garmin: калории, пульс, сон, вес, воду и тренировки.</li>
<li>Каждую ночь сохраняет копию ваших данных на ваш собственный Google Диск.</li>
</ul>
<h2>Зачем нужен Google</h2>
<ul>
<li><b>Адрес почты и номер аккаунта</b> нужны, чтобы узнать вас при входе и проверить приглашение.</li>
<li><b>Доступ к файлам, созданным самим приложением</b>, нужен для копий на вашем Диске. Остальные файлы на Диске
сервер не видит.</li>
</ul>
<p>Подробности: <a href="/privacy">политика конфиденциальности</a> и <a href="/terms">условия использования</a>.</p>
<h2>Как подключиться</h2>
<p>Попросите владельца вас пригласить, затем добавьте сервер в свой чат: Claude, ChatGPT, Gemini
или другое приложение с поддержкой MCP. Вход откроется сам.</p>
<div lang="en">
<h2>In English</h2>
<p>Health Hub is a private, non-commercial server for its owner's family and friends. It keeps a food diary, calculates
the calories and macronutrients left for the day, optionally reads the user's own Garmin data, and works through
an AI chat app such as Claude, ChatGPT or Gemini. Only invited people can sign in.</p>
<p>It requests your Google email address and account ID to sign you in and check your invitation, and access
to the Drive
files it creates itself to save nightly backups of your data to your own Google Drive. It cannot see your other files.
See the <a href="/privacy">privacy policy</a> and <a href="/terms">terms of use</a>.</p>
</div>
"""

PRIVACY = f"""
<p>Health Hub — личный некоммерческий сервер для семьи и друзей владельца. Обновлено {UPDATED}.
<a href="#en">English version</a></p>
<h2>Что сервер получает от Google</h2>
<ul>
<li><b>Адрес почты и постоянный номер аккаунта.</b> По ним сервер узнаёт вас при входе и проверяет приглашение.</li>
<li><b>Доступ к файлам, которые создал сам Health Hub</b> (разрешение drive.file). Сервер создаёт на вашем Диске папку
Health Hub, кладёт туда копии ваших данных и удаляет старые. Другие файлы ему недоступны.</li>
</ul>
<p>Пароль от Google сервер не видит. Без доступа к Диску всё работает, но копии не сохраняются.</p>
<h2>Что хранится на сервере</h2>
<ul>
<li>адрес почты, номер аккаунта Google, часовой пояс и ключ доступа к Google;</li>
<li>дневник питания, сохранённые блюда, добавки и их приём, вес и ваши цели;</li>
<li>пол и год рождения, если вы назвали их для норм витаминов и минералов;</li>
<li>если вы подключили Garmin: ключ Garmin и всё, что Garmin отдаёт по нему: показатели здоровья,
профиль, тренировки с маршрутом, а если вы ведёте их в Garmin, то и дневник питания и календарь цикла;</li>
<li>если вы загрузили полный архив Garmin: пульс, стресс, дыхание, сон, вода, калории из MyFitnessPal, рекорды и
снаряжение из него. Сам файл после разбора удаляется;</li>
<li>адреса приглашённых людей и то, какой детский профиль к какому родителю привязан.</li>
</ul>
<p>Фотографии еды на сервер не попадают. Ключи Google и Garmin хранятся зашифрованными, пароль от Garmin не нужен.
Сами записи о здоровье и копии на Диске дополнительно не шифруются. Соединение с сервером защищено HTTPS.
На страницах входа используется один временный cookie, рекламы и счётчиков нет.</p>
<h2>Кто получает данные</h2>
<ul>
<li><b>Каждое приложение, которое вы подключили</b>, например Claude, ChatGPT или Gemini. Оно получает данные,
которые запрашивает, чтобы вам
ответить. Дальше действуют правила этого приложения. Отключить приложение можно в чате.</li>
<li><b>Google</b> хранит копии на вашем Диске.</li>
<li><b>Хостинг</b>, на котором работает сервер.</li>
<li><b>Владелец сервера</b> технически может открыть базу. Он делает это только для ремонта и защиты сервера, по вашей
просьбе или по требованию закона.</li>
</ul>
<p>Другие приглашённые ваших данных не видят. Исключение — детский профиль.
Данные не продаются, не идут в рекламу и не используются сервером
для обучения ИИ.</p>
<h2>Детский профиль</h2>
<p>Владелец сервера может сделать аккаунт своего ребёнка детским и привязать к своему. После этого:</p>
<ul>
<li><b>родитель видит дневник питания ребёнка</b>, в том числе прежние записи, съеденное, норму и остаток, может
добавлять, исправлять и удалять записи о еде;</li>
<li>норму задаёт только родитель. Вес, данные Garmin и список добавок ребёнка сервер родителю не показывает,
но в сводке витаминов видно, сколько их пришло из добавок;</li>
<li>данные ребёнка получают и приложения, через которые о них спрашивает родитель;</li>
<li>ребёнок видит, кто к нему привязан, на странице входа и в чате;</li>
<li>удалить все данные ребёнка может родитель. Он же может отвязать профиль, и тогда доступ к нему закрывается.</li>
</ul>
<p>Health Hub использует и передаёт сведения, полученные из Google API, по правилам
<a href="https://developers.google.com/terms/api-services-user-data-policy">Google API Services User Data Policy</a>,
включая требования Limited Use.</p>
<h2>Сколько хранятся данные и как их удалить</h2>
<ul>
<li>Данные на сервере хранятся, пока вы их не удалите, а данные детского профиля —
пока их не удалит родитель. Напишите в чате: «Удали все мои данные из Health Hub».</li>
<li>На Диске остаются копии за последние 14 дней и первая копия каждого месяца, а также подробные данные Garmin
и файлы тренировок. Удаление с сервера их не затрагивает,
папку Health Hub вы удаляете сами.</li>
<li>Доступ к Google можно отозвать в <a href="https://myaccount.google.com/connections">настройках аккаунта Google</a>.
После этого новые копии не сохраняются, а данные на сервере остаются до удаления.</li>
<li>Если владелец закрыл вам доступ, данные тоже остаются. Попросите его удалить их.</li>
</ul>
<h2>Вопросы</h2>
<p>Напишите владельцу, который вас пригласил. Его адрес также указан в окне входа Google: нажмите там на название
приложения.</p>
<div lang="en" id="en">
<h2>Privacy policy in English</h2>
<p>Health Hub is a private, non-commercial server for its owner's family and friends.</p>
<p><b>Google data we access and why.</b> Your email address and account ID, to sign you in and check your invitation.
Access to the Drive files created by Health Hub itself (drive.file), to save backups of your data to your own
Google Drive
and delete old ones. Health Hub cannot see your other files or your Google password.</p>
<p><b>What we store.</b> Your email address, Google account ID, time zone, food diary, saved dishes, weight and targets.
If you connect
Garmin, also everything its API provides: health metrics, profile, workouts with
routes, and, if you keep them in Garmin, food logs and menstrual cycle data. If you upload your full Garmin export,
heart rate, stress, respiration, sleep, hydration, MyFitnessPal calories, records and gear from it; the file itself is
deleted after processing. Google and Garmin credentials are stored
encrypted. Health records and Drive backups have no additional encryption. Connections use HTTPS.</p>
<p><b>Who receives data.</b> Each app you connect, such as Claude, ChatGPT or Gemini, receives the data it
requests to answer you.
Google stores the backups in your Drive. Other invited people cannot see your data, except for child profiles.
The hosting provider runs the server. The server owner can technically open
the database and does so only for maintenance and security, at your request, or when required by law. Data is not sold,
used for advertising, or used by the server to train AI models.</p>
<p><b>Child profiles.</b> The server owner can turn their own child's account into a child profile linked to theirs.
The parent then sees the child's food diary, including earlier entries, the amounts eaten, the calorie target and what
is left, can add, edit and delete food entries, and is the only one who sets the target. The server does not show the
parent the child's weight or Garmin data. Apps the parent uses to ask about the child also receive that data. The child
can see who is linked on the sign-in page and in the chat. The parent can delete all of the child's data or unlink
the profile, which ends the parent's access.</p>
<p>Health Hub's use and transfer of information received from Google APIs adheres to the
<a href="https://developers.google.com/terms/api-services-user-data-policy">Google API Services User Data Policy</a>,
including the Limited Use requirements.</p>
<p><b>Retention and deletion.</b> Data stays on the server until you delete it by asking in the chat: "Delete all my
Health Hub data". Backups in your Drive are kept for 14 days, plus the first one of each month, and detailed
Garmin data and workout files are kept, and you
delete that folder
yourself. You can revoke access in your
<a href="https://myaccount.google.com/connections">Google Account settings</a>; this stops new backups but
does not delete
data on the server. If the owner has closed your access, ask the owner to delete your data.</p>
<p><b>Contact.</b> Write to the owner who invited you. The contact address is also shown on the Google
sign-in screen when
you click the app name.</p>
</div>
"""

TERMS = f"""
<p>Обновлено {UPDATED}. Подключая Health Hub, вы соглашаетесь с этими условиями.</p>
<ul>
<li>Health Hub — личный некоммерческий сервер. Пользоваться им можно бесплатно и только по приглашению владельца.</li>
<li>Это не медицинский сервис. Калории и состав еды приблизительны, данные часов тоже. Решения о здоровье, лечении
и диете принимайте с врачом.</li>
<li>Детским можно сделать только аккаунт своего ребёнка. Сколько калорий ему нужно, уточните у педиатра.</li>
<li>У приложений чата есть свои возрастные ограничения, их нужно соблюдать.</li>
<li>Подключайте только свои аккаунты Google и Garmin и не передавайте доступ другим.</li>
<li>Сервер работает как есть: возможны ошибки, перерывы и потеря данных. Владелец может изменить или закрыть его
и отозвать приглашение.</li>
<li>Перестать пользоваться можно в любой момент: удалите свои данные через чат и отключите коннектор.</li>
<li>Google, Garmin и приложения чата работают по собственным условиям. Health Hub не связан с этими компаниями.</li>
</ul>
<p>Как сервер обращается с данными, описано в <a href="/privacy">политике конфиденциальности</a>.</p>
<div lang="en">
<h2>Terms in English</h2>
<p>Health Hub is a private, non-commercial server, free and available by invitation only. It is not a medical service:
nutrition and activity figures are estimates, so consult a doctor about health decisions. Only your own child's account
may be made a child profile; ask a pediatrician how many calories they need. Chat apps have their own age limits, which
you must follow. Connect only your own Google
and Garmin accounts. The server is provided as is, may have errors, interruptions or data loss, and may be changed or
closed by its owner. You can stop at any time by deleting your data in the chat and removing the connector.
Health Hub is
not affiliated with Google, Garmin, Anthropic or OpenAI. See the <a href="/privacy">privacy policy</a>.</p>
</div>
"""
