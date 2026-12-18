"""Create a set of demo workshops with students and results, to see the site under real volume.

    python manage.py seed_demo            # create the demo set (does nothing if it already exists)
    python manage.py seed_demo --reset    # delete the demo set and build it again
    python manage.py seed_demo --clear    # delete the demo set
    python manage.py seed_demo --with-login   # on your own machine: one demo student can log in

Everything this command creates is marked, and only marked rows are ever deleted:

* workshops whose slug starts with "demo-" (with their quizzes, questions and attempts)
* non-staff students whose email is demo-<number>@example.com or demo-student@example.com

The data is the same on every run (a seeded random generator); only the dates move,
because they are counted from the moment the command runs. One quiz is live for about
three hours after seeding. Run --reset to make it live again.

No demo account can log in unless --with-login is given. That flag gives
demo-student@example.com a password that is written in this file, so it is for a
developer's machine only: on a public site anyone could log in with it and take a
real quiz. Server start-up (seed_final --demo) never passes it.

This is for a development or staging database. On a site students are using, the live
demo quiz would become the workshop shown on the home page.
"""
import random
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.auth.hashers import make_password
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from quiz.models import (
    Answer,
    Attempt,
    Choice,
    Question,
    Quiz,
    Workshop,
    clear_leaderboard_cache,
)

SLUG_PREFIX = "demo-"
DEMO_EMAIL_REGEX = r"^demo-([0-9]+|student)@example\.com$"
LOGIN_EMAIL = "demo-student@example.com"
LOGIN_PASSWORD = "demo-pass-1"
LOGIN_NAME = "Aarohi Gurung"
SEED = 20261218

# ---------------------------------------------------------------------------
# Questions: (text, [choices, the FIRST one is correct], explanation[, points]).
# Choices are shuffled when they are stored, so the correct one moves around.
# ---------------------------------------------------------------------------

WEB_1 = [
    ("What does HTML stand for?",
     ["HyperText Markup Language",
      "High Transfer Machine Language",
      "Hyperlink and Text Management Language",
      "Home Tool Markup Language"],
     "HTML is a markup language: it marks up text with tags that describe the structure of a page."),
    ("Which tag creates a link to another page?",
     ["<a>", "<link>", "<href>", "<nav>"],
     "The anchor tag <a> with an href attribute makes a link. <link> connects files such as stylesheets, and href is an attribute, not a tag."),
    ("Which attribute of <img> gives the text used when the image cannot be seen?",
     ["alt", "src", "title", "caption"],
     "The alt text is read out by screen readers and shown if the image fails to load. src is the address of the image file."),
    ("Which element holds the main heading of a page?",
     ["<h1>", "<h6>", "<head>", "<header>"],
     "<h1> is the top-level heading and <h6> the smallest. <head> holds information about the page, not visible headings."),
    ("Where does the content a visitor sees on the page go?",
     ["Inside <body>", "Inside <head>", "Inside <title>", "Inside <meta>"],
     "Everything shown in the browser window sits in <body>. <head> holds the title, metadata and links to styles."),
]

WEB_2 = [
    ("Which CSS property changes the colour of text?",
     ["color", "font-color", "text-color", "background-color"],
     "The property is simply color. background-color changes what is behind the text; the other two do not exist."),
    ("In the CSS box model, what is the space between the content and the border?",
     ["Padding", "Margin", "Outline", "Gap"],
     "From the inside out: content, padding, border, margin. Margin is the space outside the border."),
    ("Which selector targets every element with class=\"card\"?",
     [".card", "#card", "card", "*card"],
     "A dot selects by class and a hash selects by id. Plain card would look for a <card> element."),
    ("Which declaration turns a container into a flexbox, placing its children in a row by default?",
     ["display: flex", "display: block", "float: flex", "position: row"],
     "display: flex makes the element a flex container, and the default flex-direction is row."),
    ("A paragraph has a class and an id. One rule uses the p selector, one the class and one the id, and each sets a different colour. Which colour is applied?",
     ["The one from the id rule",
      "The one from the class rule",
      "The one from the p rule",
      "Whichever rule is written first in the file"],
     "An id selector is more specific than a class selector, which is more specific than an element selector. The most specific rule wins."),
]

WEB_3 = [
    ("Which keyword declares a variable that cannot be reassigned?",
     ["const", "let", "var", "static"],
     "A const binding cannot be assigned a second time. let and var can."),
    ("What does console.log(\"5\" + 2) print?",
     ["52", "7", "10", "An error"],
     "When one side of + is a string, JavaScript joins the two as text, so the result is the string 52."),
    ("What does the === operator check?",
     ["That two values are equal and of the same type",
      "That two values are equal after converting their types",
      "That a value has been assigned to a variable",
      "Only that two values have the same type"],
     "=== is strict equality: no type conversion happens, so 5 === \"5\" is false."),
    ("What does [10, 20, 30].length return?",
     ["3", "2", "30", "60"],
     "length is the number of items in the array. The last index is 2, but there are 3 items."),
    ("Which line correctly starts a function named greet?",
     ["function greet() {", "func greet() {", "def greet():", "function: greet {"],
     "JavaScript uses the function keyword followed by the name and parentheses. def belongs to Python."),
]

WEB_4 = [
    ("What is the DOM?",
     ["The browser's tree of objects for the page, which JavaScript can read and change",
      "A CSS framework for building layouts",
      "The database where a website stores its users",
      "The server that sends the page to the browser"],
     "The Document Object Model is how the browser represents the HTML in memory. Changing it changes what is on screen."),
    ("Which call finds the element with id=\"total\"?",
     ["document.getElementById(\"total\")",
      "document.getElementByClass(\"total\")",
      "document.find(\"#total\")",
      "window.id(\"total\")"],
     "getElementById returns the one element with that id. document.querySelector(\"#total\") would also work."),
    ("Which call runs the function save when a button is clicked?",
     ["button.addEventListener(\"click\", save)",
      "button.attachClick(save)",
      "button.listen(\"click\", save)",
      "button.on(\"press\", save)"],
     "addEventListener takes the event name and the function to call. Note that save is passed, not called."),
    ("Which property changes the text shown inside an element?",
     ["textContent", "className", "id", "style"],
     "Setting element.textContent replaces the text inside it. className and style change how it looks, not what it says."),
    ("In a form's submit handler, what does event.preventDefault() do?",
     ["Stops the browser's default action, such as reloading the page",
      "Deletes the form from the page",
      "Stops every other script on the page",
      "Removes the event listener after it has run once"],
     "By default a submitted form sends a request and loads a new page. preventDefault lets your code handle the data instead."),
]

WEB_5 = [
    ("What does a CSS media query do?",
     ["Applies styles only when a condition, such as the screen width, is met",
      "Loads images faster on slow connections",
      "Plays audio and video on the page",
      "Sends a search query to a database"],
     "For example @media (max-width: 600px) applies its rules only on narrow screens."),
    ("What does <meta name=\"viewport\" content=\"width=device-width, initial-scale=1\"> do?",
     ["Tells phones to lay the page out at the width of the device instead of a zoomed-out desktop width",
      "Stops the page from being opened on a phone",
      "Makes every image on the page fill the screen",
      "Sets the default font size to 1 pixel"],
     "Without it, mobile browsers pretend to be about 980 pixels wide and shrink the page, so responsive CSS never applies."),
    ("Which CSS unit is relative to the font size of the root element?",
     ["rem", "px", "cm", "pt"],
     "1rem equals the font size of the <html> element, usually 16 pixels. The other three are fixed sizes."),
    ("What does git commit do?",
     ["Records a snapshot of the staged changes in your local repository",
      "Uploads your files to GitHub",
      "Downloads the latest changes from the server",
      "Deletes files that are not tracked"],
     "A commit is saved locally. git push is the command that sends commits to a remote such as GitHub."),
    ("Which HTTP status code means the page was not found?",
     ["404", "200", "301", "500"],
     "200 is OK, 301 is a permanent redirect and 500 is a server error."),
]

DATA_1 = [
    ("In a table of student records, what does one row usually represent?",
     ["One record, for example one student",
      "One feature, for example age",
      "The title of the dataset",
      "The data type of a column"],
     "Rows are records (observations) and columns are features (variables)."),
    ("Which of these is a categorical value?",
     ["The district a student lives in",
      "A student's height in centimetres",
      "The temperature at noon",
      "An exam score out of 100"],
     "Categorical data names a group. The other three are numbers you can measure and average."),
    ("Five students score 40, 50, 60, 70 and 80. What is the mean?",
     ["60", "50", "70", "300"],
     "Add them up (300) and divide by how many there are (5)."),
    ("What is the median of 3, 5, 7, 9 and 100?",
     ["7", "24.8", "9", "100"],
     "The median is the middle value once sorted. 24.8 is the mean, which the single large value pulls upwards."),
    ("Which Python library is most commonly used to load and work with tables of data?",
     ["pandas", "requests", "pygame", "flask"],
     "pandas provides the DataFrame, a table with labelled rows and columns."),
]

DATA_2 = [
    ("Some cells in a column are empty. What are these called?",
     ["Missing values", "Outliers", "Duplicates", "Labels"],
     "Missing values have to be handled before modelling, for example by removing those rows or filling them in."),
    ("Which chart best shows how one number changes over time?",
     ["A line chart", "A pie chart", "A histogram", "A word cloud"],
     "A line chart puts time on the horizontal axis, so rises and falls are easy to follow."),
    ("What is an outlier?",
     ["A value that lies far from most of the others",
      "The most common value in a column",
      "The average of a column",
      "A cell with no value in it"],
     "Outliers can be mistakes or real but unusual cases. Either way they should be looked at, because they distort averages."),
    ("Which chart shows how the values of a single numeric column are distributed?",
     ["A histogram", "A line chart", "A pie chart", "A map"],
     "A histogram groups the values into ranges and shows how many fall into each."),
    ("Ice cream sales and temperature have a strong positive correlation. What does that tell you?",
     ["They tend to rise together, but it does not prove that one causes the other",
      "Selling ice cream makes the weather warmer",
      "When one rises the other falls",
      "The two are unrelated"],
     "Correlation measures how two things move together. Working out the cause needs more than that."),
]

DATA_3 = [
    ("What is supervised learning?",
     ["Training a model on examples that include the correct answers",
      "Training a model without any data",
      "Grouping data that has no labels",
      "Having a person check each prediction by hand"],
     "The correct answers are called labels. The model learns the link between the inputs and the labels."),
    ("Predicting the price of a house is what kind of task?",
     ["Regression", "Classification", "Clustering", "Translation"],
     "Regression predicts a number. Classification predicts a category."),
    ("Deciding whether an email is spam or not spam is what kind of task?",
     ["Classification", "Regression", "Clustering", "Dimensionality reduction"],
     "There are two possible categories, so it is a (binary) classification problem."),
    ("Why do we hold back a test set?",
     ["To measure how well the model works on data it has not seen",
      "To make training faster",
      "To keep a backup copy of the data",
      "To give the model more data to learn from"],
     "A model can memorise its training data. Only unseen data shows whether it has learned something general."),
    ("A model scores 99% on its training data but 60% on new data. What is this called?",
     ["Overfitting", "Underfitting", "Normalisation", "Regularisation"],
     "The model has learned the training examples too closely, including their noise, and does not generalise."),
    ("A dataset is used to predict exam results from study hours and attendance. What are study hours and attendance?",
     ["Features", "Labels", "Models", "Predictions"],
     "Features are the inputs. The exam result, the thing being predicted, is the label."),
]

DATA_4 = [
    ("What is accuracy?",
     ["The share of predictions that are correct",
      "The time it takes to train the model",
      "The number of features in the dataset",
      "The number of rows in the dataset"],
     "Accuracy is correct predictions divided by all predictions."),
    ("95 of 100 emails are not spam. A model that always answers \"not spam\" has what accuracy?",
     ["95%", "5%", "50%", "100%"],
     "It is right 95 times out of 100 while catching no spam at all, which is why accuracy alone can mislead on unbalanced data."),
    ("What does a confusion matrix show?",
     ["The counts of correct and wrong predictions for each class",
      "The weights inside the model",
      "The time each training round took",
      "The number of missing values in each column"],
     "It shows which classes the model mixes up, for example how much real spam was marked as not spam."),
    ("In scikit-learn, which method trains a model on data?",
     ["fit", "predict", "score", "transform"],
     "model.fit(X, y) learns from the data. predict is used afterwards on new inputs."),
]

DATA_5 = [
    ("What is a neural network made of?",
     ["Layers of connected units whose weights are adjusted during training",
      "If-else rules written by a programmer",
      "A table of stored questions and answers",
      "One equation chosen by hand"],
     "Each unit combines its inputs using weights. Training changes the weights so the output gets closer to the right answer."),
    ("What changes inside a neural network while it is being trained?",
     ["Its weights", "The training data", "The number of input features", "The programming language"],
     "Training nudges the weights, a little at a time, to reduce the error."),
    ("What is one full pass through the training data called?",
     ["An epoch", "A batch", "A layer", "A step"],
     "A batch is a small group of examples, and a step is one update. An epoch is every example seen once."),
    ("Which hardware is commonly used to speed up deep learning?",
     ["A GPU", "A hard disk", "A network router", "A sound card"],
     "GPUs carry out many simple calculations in parallel, which is what training a neural network needs."),
]

DATA_6 = [
    ("What does a large language model do when it writes text?",
     ["Predicts a likely next token again and again",
      "Searches the internet for the answer",
      "Copies sentences from a database",
      "Turns the question into code and runs it"],
     "Each step picks a likely next token given the text so far, and the text grows one token at a time."),
    ("What is a hallucination?",
     ["The model stating something false with confidence",
      "The model crashing in the middle of a reply",
      "The model refusing to answer",
      "The model answering slowly"],
     "The model produces likely text, which is not the same as checked facts."),
    ("The training data has very few examples from one group of people. What is the likely result?",
     ["The model works worse for that group",
      "The model trains faster and is more accurate",
      "The model treats every group exactly the same",
      "Nothing changes"],
     "A model can only learn from what it is shown. Gaps in the data become bias in the predictions."),
    ("Which of these should you not paste into a public AI chatbot?",
     ["Your customers' personal data",
      "A paragraph from Wikipedia",
      "Your own question about Python",
      "A recipe for momo"],
     "Personal and confidential data should not be shared with outside services without permission."),
]

CLOUD_1 = [
    ("What is cloud computing?",
     ["Renting computing resources over the internet and paying for what you use",
      "Keeping all your files on your own laptop",
      "Software for forecasting the weather",
      "A kind of wireless network"],
     "Servers, storage and databases are run by a provider and rented on demand."),
    ("You rent a virtual machine and manage its operating system yourself. Which service model is this?",
     ["Infrastructure as a Service (IaaS)",
      "Software as a Service (SaaS)",
      "Function as a Service (FaaS)",
      "On-premises hosting"],
     "With IaaS the provider runs the hardware and you look after the operating system and everything above it."),
    ("Using Gmail in a browser is an example of which service model?",
     ["Software as a Service (SaaS)",
      "Infrastructure as a Service (IaaS)",
      "Platform as a Service (PaaS)",
      "A private data centre"],
     "With SaaS you use finished software and the provider runs everything behind it."),
    ("What does scaling horizontally mean?",
     ["Adding more servers to share the load",
      "Giving one server more CPU and memory",
      "Moving the servers to another country",
      "Switching servers off to save money"],
     "More machines is horizontal scaling. A bigger machine is vertical scaling."),
]

CLOUD_2 = [
    ("What is a Docker image?",
     ["A read-only template holding an app and everything it needs, from which containers are started",
      "A running instance of an app",
      "A virtual machine with its own kernel",
      "A screenshot of a server"],
     "An image is the packaged app. A container is a running instance of an image."),
    ("Which file holds the instructions for building an image?",
     ["Dockerfile", "docker-compose.yml", "package.json", "Makefile"],
     "docker build reads the Dockerfile. docker-compose.yml describes how to run one or more containers together."),
    ("Which command lists the containers that are running?",
     ["docker ps", "docker images", "docker run", "docker build"],
     "docker ps shows running containers, and docker ps -a includes stopped ones."),
    ("How is a container different from a virtual machine?",
     ["It shares the host's kernel, so it is lighter and starts faster",
      "It carries a complete operating system kernel of its own",
      "It cannot run on Linux",
      "It always needs a graphical desktop"],
     "A virtual machine emulates a whole computer. A container isolates processes on the host's kernel."),
    ("In docker run -p 8080:80 nginx, what does -p 8080:80 do?",
     ["Maps port 8080 on the host to port 80 in the container",
      "Maps port 80 on the host to port 8080 in the container",
      "Opens both ports inside the container only",
      "Blocks ports 8080 and 80"],
     "The order is host:container, so the site is reached at localhost:8080."),
]

CLOUD_3 = [
    ("What is continuous integration?",
     ["Merging changes often, with an automatic build and tests on every change",
      "Releasing a new version once a year",
      "Writing code without testing it",
      "Copying files to the server by hand"],
     "Small, frequent merges checked by automated tests catch problems while they are still easy to fix."),
    ("A test step fails in the pipeline. What should normally happen?",
     ["The pipeline stops and the change is not deployed",
      "The change is deployed anyway",
      "The failing test is deleted automatically",
      "The production server restarts"],
     "The pipeline exists to stop broken changes before they reach users."),
    ("Where should a pipeline keep a database password?",
     ["In the CI system's encrypted secrets",
      "In a text file committed to the repository",
      "In the README",
      "Printed in the build log"],
     "Secrets in a repository or a log can be read by anyone with access, and they stay in the history."),
    ("What is continuous deployment?",
     ["Every change that passes the pipeline is released to production automatically",
      "Deploying by hand once a week",
      "Keeping the app running without restarts",
      "Taking a backup after every release"],
     "Continuous delivery keeps every change ready to release. Continuous deployment also releases it without a manual step."),
]

CLOUD_4 = [
    ("What is monitoring for?",
     ["Knowing how a system is behaving and being told when something goes wrong",
      "Making code compile faster",
      "Replacing automated tests",
      "Encrypting the database"],
     "You cannot fix what you cannot see. Monitoring collects metrics and logs and raises alerts."),
    ("Which of these is a metric?",
     ["CPU usage measured every minute",
      "An error message with a stack trace",
      "The source code of the app",
      "A Dockerfile"],
     "A metric is a number measured over time. An error message with a stack trace is a log entry."),
    ("What is a log?",
     ["A timestamped record of events written by an app or a system",
      "A chart of CPU usage",
      "A backup of the database",
      "A container image"],
     "Logs record what happened and when, which is what you read when working out why something failed."),
    ("What is an alert for?",
     ["Telling people when a measurement crosses a limit that needs attention",
      "Storing logs for a year",
      "Making deployments faster",
      "Restarting the servers every hour"],
     "A good alert means someone has to act. Too many alerts and people stop reading them."),
]

MOBILE_1 = [
    ("Which language are Flutter apps written in?",
     ["Dart", "Kotlin", "Swift", "JavaScript"],
     "Flutter uses Dart. Kotlin and Swift are the native languages of Android and iOS."),
    ("Which Dart keyword declares a variable that is set once, with a value worked out while the app runs?",
     ["final", "var", "dynamic", "void"],
     "A final variable can be assigned only once. var and dynamic variables can be reassigned."),
    ("In Dart with null safety, what does String? name mean?",
     ["name may hold a String or null",
      "name can never be null",
      "name is private to the file",
      "Giving name a value is optional for the compiler to check"],
     "The question mark makes the type nullable. Without it, the variable must always hold a String."),
    ("Which function is the entry point of every Dart program?",
     ["main()", "runApp()", "start()", "init()"],
     "Execution starts at main(). In a Flutter app, main() then calls runApp() with the root widget."),
]

MOBILE_2 = [
    ("In Flutter, what is almost everything on the screen?",
     ["A widget", "An activity", "A fragment", "A view controller"],
     "Text, buttons, padding and layout are all widgets, nested inside one another."),
    ("Which method of a StatelessWidget describes its user interface?",
     ["build", "render", "createView", "display"],
     "Flutter calls build(context) and shows the widgets it returns."),
    ("What does hot reload do?",
     ["Puts your changed code into the running app and keeps its current state",
      "Uninstalls and reinstalls the app",
      "Clears all the app's stored data",
      "Publishes the app to the store"],
     "Hot reload shows a change in about a second without losing where you are in the app."),
    ("Which widget gives a page its basic structure, with an app bar and a body?",
     ["Scaffold", "Container", "Column", "Text"],
     "Scaffold provides slots for the app bar, body, floating action button, drawer and more."),
]

MOBILE_3A = [
    ("Which widget lays its children out vertically?",
     ["Column", "Row", "Stack", "Center"],
     "Column goes top to bottom and Row goes side by side."),
    ("Which widget places its children on top of one another?",
     ["Stack", "Row", "ListView", "Padding"],
     "Stack layers its children, for example text over an image."),
    ("Inside a Row, what does wrapping a child in Expanded do?",
     ["Makes it fill the space left over along the row",
      "Hides it when space runs out",
      "Makes it scroll",
      "Fixes its width at 100 pixels"],
     "Expanded takes the remaining space on the main axis. Several Expanded children share it."),
    ("Which property of a Row controls how its children are spaced horizontally?",
     ["mainAxisAlignment", "crossAxisAlignment", "textDirection", "padding"],
     "The main axis of a Row is horizontal. crossAxisAlignment controls the vertical position."),
]

MOBILE_3B = [
    ("A Column has more children than fit on the screen and shows yellow and black stripes. What is a simple fix?",
     ["Wrap it in a SingleChildScrollView",
      "Wrap each child in a Center",
      "Make the font larger",
      "Remove the Scaffold"],
     "The stripes mean overflow. Making the content scrollable gives it room. A ListView would also work."),
    ("Which widget adds empty space around its child?",
     ["Padding", "Expanded", "Stack", "Divider"],
     "Padding insets its child by the amount given in EdgeInsets."),
    ("In a Column, which direction is the cross axis?",
     ["Horizontal", "Vertical", "Front to back", "A Column has no cross axis"],
     "The main axis of a Column is vertical, so the cross axis is horizontal."),
    ("You are building a product card for a shop app. A Row holds an Image that is 80 pixels wide, followed by a Text widget with a long product description. "
     "On a narrow phone the text runs off the right edge of the screen and Flutter paints the overflow warning over it. "
     "Which change fixes the overflow and still lets the description wrap on to as many lines as it needs?",
     ["Wrap the Text in an Expanded widget, so that it is limited to the width left over after the image and wraps inside it",
      "Wrap the whole Row in a Center widget, so that the image and the description are centred on the screen together",
      "Set mainAxisAlignment to MainAxisAlignment.spaceBetween, so that the image and the description are pushed to opposite edges",
      "Give the Image a width of double.infinity, so that it takes all the space the Row has to offer before the text is laid out"],
     "A Row lets its children be as wide as they like. Expanded (or Flexible) gives the Text a fixed share of the width, and text wraps when it has a width limit.",
     3),
]

MOBILE_4 = [
    ("What must you call so that Flutter rebuilds a StatefulWidget after its data changes?",
     ["setState", "build", "runApp", "initState"],
     "setState tells Flutter the state has changed, and Flutter calls build again."),
    ("Which kind of widget suits a screen that never changes after it is built?",
     ["StatelessWidget", "StatefulWidget", "InheritedWidget", "AnimatedWidget"],
     "If nothing changes, there is no state to keep, so a StatelessWidget is enough."),
    ("Where does a StatefulWidget keep the data that changes?",
     ["In its State object", "In pubspec.yaml", "In main()", "In the MaterialApp"],
     "The widget itself is immutable. Its State object lives on between rebuilds and holds the changing values."),
    ("You change a variable in a State class but do not call setState. What happens on screen?",
     ["Nothing changes until something else causes a rebuild",
      "The app crashes",
      "The screen updates straight away",
      "The variable is reset to null"],
     "The value does change in memory, but Flutter is never told to redraw, so the old value stays on screen."),
]

MOBILE_5 = [
    ("Which call opens a new screen on top of the current one?",
     ["Navigator.push", "Navigator.pop", "Navigator.open", "runApp"],
     "Screens form a stack. push adds a screen to the top."),
    ("Which call goes back to the previous screen?",
     ["Navigator.pop", "Navigator.push", "Navigator.back", "exit(0)"],
     "pop removes the top screen and shows the one underneath."),
    ("Which widget is used for typing a line of text?",
     ["TextField", "Text", "RichText", "InputBox"],
     "Text and RichText only display text. TextField accepts input."),
    ("What is a TextEditingController for?",
     ["Reading and changing the text in a TextField",
      "Running animations",
      "Moving between screens",
      "Setting the theme colours"],
     "controller.text gives the current input, and it can also be used to clear or pre-fill the field."),
    ("Which widget groups input fields so that they can be validated together?",
     ["Form", "Column", "Scaffold", "Card"],
     "A Form with a GlobalKey lets you call validate() on every field inside it at once."),
    ("What should a TextFormField validator return when the input is valid?",
     ["null", "true", "The text \"ok\"", "0"],
     "A validator returns the error message to show, or null when there is no error."),
    ("Which widget shows a long scrolling list and builds only the items that are visible?",
     ["ListView.builder", "Column", "Row", "Stack"],
     "ListView.builder creates items as they scroll into view, so a list of thousands stays fast."),
    ("Which widget shows a short message at the bottom of the screen?",
     ["SnackBar", "AppBar", "Drawer", "FloatingActionButton"],
     "A SnackBar appears briefly at the bottom, for example to say \"Saved\"."),
    ("Which file lists the packages a Flutter project depends on?",
     ["pubspec.yaml", "main.dart", "AndroidManifest.xml", "build.gradle"],
     "Dependencies, assets and the app version are declared in pubspec.yaml."),
    ("Which command downloads the packages listed in that file?",
     ["flutter pub get", "flutter run", "flutter doctor", "flutter clean"],
     "flutter pub get fetches the dependencies. flutter doctor checks that your setup is complete."),
    ("What does await do inside an async function?",
     ["Pauses that function until the Future completes, without freezing the interface",
      "Freezes the whole app until the Future completes",
      "Runs the line twice",
      "Cancels the Future"],
     "Only the async function waits. The rest of the app keeps responding."),
    ("What does an async function that produces a String return?",
     ["Future<String>", "String", "Stream<String>", "void"],
     "An async function always returns a Future. The String arrives when the Future completes."),
]

MOBILE_6 = [
    ("Which data format do most REST APIs send?",
     ["JSON", "JPEG", "PDF", "MP3"],
     "JSON is text made of objects and lists, and it is easy for both people and programs to read."),
    ("Which HTTP method fetches data without changing it?",
     ["GET", "POST", "DELETE", "PUT"],
     "GET reads. POST creates, PUT replaces and DELETE removes."),
    ("Which Dart function turns a JSON string into maps and lists?",
     ["jsonDecode", "jsonEncode", "toString", "int.parse"],
     "jsonDecode parses the text. jsonEncode goes the other way."),
    ("Which widget builds the interface from the loading, error and finished states of a Future?",
     ["FutureBuilder", "ListView", "Scaffold", "GestureDetector"],
     "FutureBuilder rebuilds when the Future completes and hands you a snapshot of its state."),
]

MOBILE_7 = [
    ("Which is a good fit for saving a small setting such as dark mode?",
     ["Key-value storage with shared_preferences",
      "A remote SQL server",
      "The app's source code",
      "An image file"],
     "shared_preferences stores small values such as booleans and strings on the device."),
    ("Which is a good fit for thousands of notes that need to be searched on the device?",
     ["A local SQLite database",
      "shared_preferences",
      "A global variable",
      "The clipboard"],
     "A database stores structured rows and can query them. The sqflite package provides SQLite in Flutter."),
    ("What happens to data kept only in a variable when the app is closed?",
     ["It is lost", "It is saved automatically", "It is uploaded to the cloud", "It moves to the SD card"],
     "Variables live in memory. Anything that must survive has to be written to storage."),
    ("Why are file and database reads done asynchronously?",
     ["So the interface does not freeze while waiting",
      "Because Dart cannot read files any other way",
      "To use more battery",
      "To make the files smaller"],
     "Storage is slow compared with drawing a frame. Waiting for it on the UI thread would make the app stutter."),
]

MOBILE_8 = [
    ("Which file format is uploaded to Google Play for a new app?",
     ["Android App Bundle (.aab)", ".exe", ".ipa", ".dmg"],
     "Google Play builds the right APK for each device from the bundle. .ipa is the iOS format."),
    ("Which build mode is used for the version sent to the store?",
     ["Release", "Debug", "Profile", "Test"],
     "Release builds are optimised and have the debugging tools removed."),
    ("Why is an Android release build signed with a key?",
     ["It proves that updates come from the same developer",
      "It makes the app run faster",
      "It makes the app smaller",
      "It translates the app"],
     "Android accepts an update only if it is signed with the same key as the installed version."),
    ("In pubspec.yaml the version is 1.2.0+5. What is the 5?",
     ["The build number", "The major version", "The number of screens", "The minimum Android version"],
     "1.2.0 is the version name people see. The number after the plus is the build number, which must go up with every upload."),
]

FUNDAMENTALS_1 = [
    ("Which component carries out the instructions of a program?",
     ["The CPU", "The RAM", "The hard disk", "The power supply"],
     "The processor (CPU) fetches and executes instructions. RAM and disks only store things."),
    ("What happens to the data in RAM when the computer is switched off?",
     ["It is lost", "It is kept permanently", "It moves to the CPU", "It is compressed"],
     "RAM is volatile: it needs power to hold data. Files on a disk or SSD stay."),
    ("What is the binary number 1010 in decimal?",
     ["10", "5", "12", "1010"],
     "From the left the places are worth 8, 4, 2 and 1, so 1010 is 8 + 2 = 10."),
    ("How many bits are in one byte?",
     ["8", "4", "16", "1024"],
     "A byte is 8 bits. 1024 is the number of bytes in a kibibyte."),
    ("Which of these is an operating system?",
     ["Linux", "Google Chrome", "Microsoft Word", "Intel Core i5"],
     "An operating system manages the hardware and runs other programs. Chrome and Word are applications, and the Core i5 is a processor."),
]

ARCHIVED_1 = [
    ("What does a URL identify?",
     ["The address of a resource on the web", "A password", "A programming language", "A kind of cable"],
     "A URL such as https://example.com/page says where something is and how to fetch it."),
    ("What does a web browser do?",
     ["Requests pages from servers and displays them",
      "Stores every website on your computer",
      "Supplies electricity to the network",
      "Replaces the operating system"],
     "The browser sends a request, receives HTML, CSS and JavaScript, and renders the page."),
    ("What does DNS do?",
     ["Translates domain names into IP addresses",
      "Encrypts your emails",
      "Speeds up the processor",
      "Blocks viruses"],
     "Computers find each other by IP address. DNS looks up the address for a name."),
]

# ---------------------------------------------------------------------------
# Students
# ---------------------------------------------------------------------------

FIRST_NAMES = [
    "Aarav", "Anjali", "Aayush", "Asmita", "Anish", "Binita", "Bibek", "Kabita", "Bishal", "Manisha",
    "Dipesh", "Nisha", "Kiran", "Pooja", "Manish", "Pratiksha", "Nabin", "Rachana", "Prakash", "Sabina",
    "Rajan", "Samjhana", "Roshan", "Sarita", "Sagar", "Shristi", "Sandesh", "Smriti", "Sujan", "Sneha",
    "Suman", "Sunita", "Sushant", "Susmita", "Ujjwal", "Swastika", "Yogesh", "Aastha", "Pratik", "Elina",
]
SURNAMES = [
    "Gurung", "Thapa", "Pun", "Adhikari", "Poudel", "Baral", "Subedi", "Tiwari", "KC", "Shrestha",
    "Lamichhane", "Bhandari", "Ghimire", "Koirala", "Acharya", "Tamang", "Rana", "Sharma", "Khadka",
    "Bastola", "Kandel", "Dhakal", "Magar",
]
N_REGULAR = 70  # demo-1 .. demo-70
# demo-71 .. demo-78: names that stress the layout.
SPECIAL_NAMES = [
    "Siddhartha Bahadur Gurung Chhetri Thapa Magar of Lakeside Ward Six, Pokhara",
    "Laxmi Narayan Prasad Upadhyaya Lamichhane Bhattarai",
    "Bishnu Maya Kumari Shrestha Pradhananga Rajbhandari",
    "BishwaPrakashNarayanBahadurLamichhaneKC2063",  # no spaces, 43 characters
    "सुनिता गुरुङ",
    "आयुष थापा मगर",
    "प्रतीक्षा अधिकारी",
    "",  # no name: pages fall back to the part of the email before the @
]


def demo_email(n):
    return f"demo-{n}@example.com"


def regular_name(n):
    """A stable, unique name for student n (1-based)."""
    i = n - 1
    first = FIRST_NAMES[i % len(FIRST_NAMES)]
    # The second term moves the surname on for the second lap of first names, so no pair repeats.
    surname = SURNAMES[(i * 17 + i // len(FIRST_NAMES) * 5) % len(SURNAMES)]
    return f"{first} {surname}"


# ---------------------------------------------------------------------------
# Workshop plan
# ---------------------------------------------------------------------------

LONG_WORKSHOP_NAME = (
    "Mobile App Development with Flutter: From Your First Widget to a Published App"
)
LONG_QUIZ_TITLE = (
    "State management, part one: StatefulWidget, setState, lifting state up, "
    "and why your counter does not update on screen"
)


def build_plan(now, live_minutes, live_time_limit):
    """The workshops and quizzes to create. Times are counted from `now`."""
    local = timezone.localtime(now)

    def day_at(days, hour, minute=0):
        return local.replace(hour=hour, minute=minute, second=0, microsecond=0) + timedelta(days=days)

    def quiz(day, title, questions, opens_at, limit=5, open_for=10, published=True,
             description="", attempts="auto"):
        return {
            "day": day, "title": title, "questions": questions, "opens_at": opens_at,
            "limit": limit, "open_for": open_for, "published": published,
            "description": description, "attempts": attempts,
        }

    live_opened = now - timedelta(minutes=15)
    return [
        {
            "slug": "demo-web-dev",
            "name": "Web Development Fundamentals",
            "description": "Five afternoons taking you from a blank file to a responsive page "
                           "published on the web: HTML, CSS, JavaScript and the tools around them.",
            "starts_on": day_at(-20, 15).date(),
            "students": list(range(1, 60)) + ["login"],  # 59 + the loginable student
            "quizzes": [
                quiz(1, "HTML: the structure of a page", WEB_1, day_at(-20, 15), 5, 10),
                quiz(2, "CSS: styling and the box model", WEB_2, day_at(-19, 15), 5, 10),
                quiz(3, "JavaScript basics", WEB_3, day_at(-18, 15), 6, 12),
                quiz(4, "The DOM and events", WEB_4, day_at(-17, 15), 6, 12),
                quiz(5, "Responsive design and publishing", WEB_5, day_at(-16, 15), 5, 10),
            ],
        },
        {
            "slug": "demo-data-ai",
            "name": "Data & AI Foundations",
            "description": "Six sessions on working with data and the ideas behind machine learning, "
                           "ending with generative AI and how to use it responsibly.",
            "starts_on": day_at(-2, 11).date(),
            "students": list(range(22, 66)) + ["login"],  # 44 + the loginable student
            "quizzes": [
                quiz(1, "Working with data", DATA_1, day_at(-2, 11), 5, 10),
                quiz(2, "Cleaning and visualising data", DATA_2, day_at(-1, 11), 5, 10),
                quiz(3, "Machine learning basics", DATA_3, live_opened, live_time_limit,
                     15 + live_minutes, attempts="live",
                     description="Open now. Answer all six questions before your timer runs out."),
                quiz(4, "Training and evaluating a model", DATA_4, day_at(1, 11), 5, 10),
                quiz(5, "Neural networks and deep learning", DATA_5, day_at(2, 11), 5, 10),
                quiz(6, "Generative AI and responsible use", DATA_6, day_at(3, 11), 5, 10),
            ],
        },
        {
            "slug": "demo-cloud-devops",
            "name": "Cloud & DevOps Essentials",
            "description": "What the cloud is, how to package an app in a container, and how to "
                           "ship it automatically. Starts next week.",
            "starts_on": day_at(7, 14).date(),
            "students": [],
            "quizzes": [
                quiz(1, "Cloud basics", CLOUD_1, day_at(7, 14), 5, 10),
                quiz(2, "Containers with Docker", CLOUD_2, day_at(8, 14), 5, 10),
                quiz(3, "CI/CD pipelines", CLOUD_3, day_at(9, 14), 5, 10),
                quiz(4, "Monitoring and logs", CLOUD_4, day_at(10, 14), 5, 10, published=False,
                     description="Draft: questions still being reviewed."),
            ],
        },
        {
            "slug": "demo-mobile",
            "name": LONG_WORKSHOP_NAME,
            "description": "Eight hands-on sessions. You write Dart from the first hour, build "
                           "layouts, manage state, call an API, store data on the phone and finish "
                           "by preparing a release build for the store.",
            "starts_on": day_at(-5, 16).date(),
            "students": list(range(1, 22)) + list(range(71, 79)) + ["login"],  # 21 + 8 + 1
            "quizzes": [
                quiz(1, "Dart basics", MOBILE_1, day_at(-5, 16, 30), 4, 8),
                quiz(2, "Your first widget", MOBILE_2, day_at(-4, 16, 30), 4, 8),
                quiz(3, "Layouts: rows and columns", MOBILE_3A, day_at(-3, 14, 0), 4, 8),
                quiz(3, "Layout challenge", MOBILE_3B, day_at(-3, 16, 30), 6, 10,
                     description="Second quiz of the day. The last question is worth 3 points."),
                quiz(4, LONG_QUIZ_TITLE, MOBILE_4, day_at(-2, 16, 30), 4, 8),
                quiz(5, "Navigation and forms: mid-course review", MOBILE_5, day_at(-1, 16, 30), 10, 15,
                     description="Twelve questions covering navigation, forms, lists, packages and async code."),
                quiz(6, "Talking to an API", MOBILE_6, day_at(1, 16, 30), 4, 8),
                quiz(7, "Storing data on the device", MOBILE_7, day_at(2, 16, 30), 4, 8),
                quiz(8, "Publishing your app", MOBILE_8, day_at(3, 16, 30), 4, 8),
            ],
        },
        {
            "slug": "demo-computer-fundamentals",
            "name": "Computer Fundamentals",
            "description": "A one-day introduction to what is inside a computer and how it works.",
            "starts_on": day_at(-6, 13).date(),
            "students": [66, 67, 68, 69, 70, "login"],
            "quizzes": [
                quiz(1, "Hardware, binary and operating systems", FUNDAMENTALS_1, day_at(-6, 13),
                     5, 10, attempts="ties"),
            ],
        },
        {
            "slug": "demo-archived",
            "name": "Internet Basics (archived pilot)",
            "description": "An old pilot run, kept for the record and hidden from students.",
            "starts_on": day_at(-60, 15).date(),
            "is_active": False,
            "students": [1, 2, 3, 4, 5],
            "quizzes": [
                quiz(1, "How the web works", ARCHIVED_1, day_at(-60, 15), 4, 8),
            ],
        },
    ]


# Computer Fundamentals: (student, correct answers out of 5, time taken ms, started ms after open).
# 67, 68 and the loginable student tie on 4 (time decides); 69 and 70 tie on score AND
# time, so the earlier submit decides.
TIES = [
    (66, 5, 102_400, 15_000),
    (67, 4, 75_300, 22_000),
    (68, 4, 118_000, 9_000),
    ("login", 4, 151_200, 30_000),
    (69, 3, 125_000, 20_000),
    (70, 3, 125_000, 50_000),
]


def demo_users():
    """Non-staff accounts this command owns. Staff and superusers are never included."""
    return get_user_model().objects.filter(
        username__regex=DEMO_EMAIL_REGEX, is_staff=False, is_superuser=False
    )


def demo_workshops():
    return Workshop.objects.filter(slug__startswith=SLUG_PREFIX)


class Command(BaseCommand):
    help = "Create (or remove) demo workshops, students and results for looking at the site with real volume."

    def add_arguments(self, parser):
        parser.add_argument("--reset", action="store_true", help="Delete the demo set, then create it again.")
        parser.add_argument("--clear", action="store_true", help="Delete the demo set and stop.")
        parser.add_argument(
            "--with-login", action="store_true",
            help=f"Let {LOGIN_EMAIL} log in with a password that is public (it is in the "
                 "source code). Only for a developer's machine, never a site students use.",
        )
        parser.add_argument(
            "--live-minutes", type=int, default=180,
            help="How long the live demo quiz stays open after seeding (default 180).",
        )
        parser.add_argument(
            "--live-time-limit", type=int, default=60,
            help="Time limit in minutes of the live demo quiz (default 60). Its in-progress "
                 "attempts stay in progress for about this long.",
        )

    # ---- entry point ----

    def handle(self, *args, reset, clear, live_minutes, live_time_limit, with_login=False,
               **options):
        self.with_login = with_login
        if reset and clear:
            raise CommandError("Use either --reset or --clear, not both.")
        if live_minutes < 1 or live_time_limit < 20:
            raise CommandError("--live-minutes must be at least 1 and --live-time-limit at least 20.")

        if clear or reset:
            self._clear()
            if clear:
                return
        elif demo_workshops().exists() or demo_users().exists():
            self.stdout.write(
                f"Demo data already exists ({self._describe()}). "
                "Nothing was changed. Use --reset to rebuild it or --clear to remove it."
            )
            return

        self.rng = random.Random(SEED)
        with transaction.atomic():
            counts = self._seed(timezone.now(), live_minutes, live_time_limit)
        for quiz in Quiz.objects.filter(workshop__slug__startswith=SLUG_PREFIX):
            clear_leaderboard_cache(quiz)

        self.stdout.write(self.style.SUCCESS(
            "Created {workshops} workshops, {quizzes} quizzes, {questions} questions, "
            "{students} students, {attempts} attempts ({in_progress} in progress), "
            "{answers} answers.".format(**counts)
        ))
        for workshop in demo_workshops().order_by("slug"):
            hidden = "" if workshop.is_active else "  (inactive: hidden from students)"
            self.stdout.write(f"  /w/{workshop.slug}/  {workshop.name}{hidden}")
        if self.with_login:
            self.stdout.write(f"Demo student login: {LOGIN_EMAIL} / {LOGIN_PASSWORD}")
        else:
            self.stdout.write(
                "No demo account can log in. To try the site as a student on your own "
                "machine, rebuild with: manage.py seed_demo --reset --with-login"
            )
        self.stdout.write(
            f"The live quiz stays open for {live_minutes} minutes. Remove everything with: "
            "manage.py seed_demo --clear"
        )

    # ---- removing ----

    def _describe(self):
        return (
            f"{demo_workshops().count()} workshops, "
            f"{Quiz.objects.filter(workshop__slug__startswith=SLUG_PREFIX).count()} quizzes, "
            f"{demo_users().count()} students"
        )

    def _clear(self):
        users = demo_users()
        workshops = demo_workshops()
        if not users.exists() and not workshops.exists():
            self.stdout.write("No demo data to remove.")
            return
        summary = self._describe()
        # Every quiz whose leaderboard is about to change: the demo quizzes, and any
        # real quiz a demo student (the loginable one) happened to take.
        touched = list(
            Quiz.objects.filter(workshop__slug__startswith=SLUG_PREFIX)
            | Quiz.objects.filter(attempts__user__in=users)
        )
        touched = list({quiz.pk: quiz for quiz in touched}.values())
        with transaction.atomic():
            workshops.delete()
            users.delete()
        for quiz in touched:
            clear_leaderboard_cache(quiz)
        self.stdout.write(f"Removed demo data: {summary}.")

    # ---- creating ----

    def _seed(self, now, live_minutes, live_time_limit):
        User = get_user_model()
        taken = User.objects.filter(username__regex=DEMO_EMAIL_REGEX)
        if taken.exists():
            # Only possible for staff accounts: demo_users() was empty or just cleared.
            names = ", ".join(taken.values_list("username", flat=True)[:5])
            raise CommandError(
                f"These accounts use a demo email address but are staff, so they are left alone: {names}. "
                "Rename them before seeding."
            )

        users = self._create_students()
        plan = build_plan(now, live_minutes, live_time_limit)

        attempts, pending_answers = [], []
        n_quizzes = n_questions = 0
        for spec in plan:
            workshop = Workshop.objects.create(
                slug=spec["slug"], name=spec["name"], description=spec["description"],
                starts_on=spec["starts_on"], is_active=spec.get("is_active", True),
            )
            members = [users[key] for key in spec["students"]]
            for quiz_spec in spec["quizzes"]:
                quiz, questions = self._create_quiz(workshop, quiz_spec)
                n_quizzes += 1
                n_questions += len(questions)
                opened = quiz.opens_at <= now
                if not (quiz.is_published and opened) or not members:
                    continue
                if quiz_spec["attempts"] == "ties":
                    made = self._tied_attempts(quiz, questions, users)
                elif quiz_spec["attempts"] == "live":
                    # The loginable student has no attempt here, so they can take it.
                    made = self._live_attempts(
                        quiz, questions, [u for u in members if u is not users["login"]], now
                    )
                else:
                    made = self._closed_attempts(quiz, questions, members, users["login"])
                for attempt, picks in made:
                    attempts.append(attempt)
                    pending_answers.append((attempt.user_id, attempt.quiz_id, picks))

        Attempt.objects.bulk_create(attempts, batch_size=500)
        attempt_ids = {
            (user_id, quiz_id): pk
            for pk, user_id, quiz_id in Attempt.objects.filter(
                quiz__workshop__slug__startswith=SLUG_PREFIX
            ).values_list("id", "user_id", "quiz_id")
        }
        answers = [
            Answer(attempt_id=attempt_ids[user_id, quiz_id], question_id=question_id, choice_id=choice_id)
            for user_id, quiz_id, picks in pending_answers
            for question_id, choice_id in picks
        ]
        Answer.objects.bulk_create(answers, batch_size=1000)

        return {
            "workshops": len(plan),
            "quizzes": n_quizzes,
            "questions": n_questions,
            "students": len(users),
            "attempts": len(attempts),
            "in_progress": sum(1 for a in attempts if a.submitted_at is None),
            "answers": len(answers),
        }

    def _create_students(self):
        """demo-1..demo-78 (cannot log in) and the demo student who can with --with-login.

        Returns {key: user}."""
        User = get_user_model()
        unusable = make_password(None)  # one hash for everybody: nobody logs in as these
        people = [(n, demo_email(n), regular_name(n)) for n in range(1, N_REGULAR + 1)]
        people += [
            (N_REGULAR + i, demo_email(N_REGULAR + i), name)
            for i, name in enumerate(SPECIAL_NAMES, start=1)
        ]
        rows = [
            User(username=email, email=email, first_name=name, password=unusable)
            for _, email, name in people
        ]
        rows.append(
            User(
                username=LOGIN_EMAIL, email=LOGIN_EMAIL, first_name=LOGIN_NAME,
                # A known password only on request: see --with-login.
                password=make_password(LOGIN_PASSWORD) if self.with_login else unusable,
            )
        )
        User.objects.bulk_create(rows)
        by_email = {u.username: u for u in demo_users()}
        users = {n: by_email[email] for n, email, _ in people}
        users["login"] = by_email[LOGIN_EMAIL]
        # How strong and how regular each student is. Stable per student across workshops.
        for key in sorted(k for k in users if k != "login"):
            users[key].demo_ability = min(0.97, max(0.25, self.rng.betavariate(5, 2.4)))
            users[key].demo_attendance = self.rng.choice([0.97, 0.93, 0.9, 0.85, 0.8, 0.6])
        users["login"].demo_ability = 0.8
        users["login"].demo_attendance = 1.0
        return users

    def _create_quiz(self, workshop, spec):
        quiz = Quiz.objects.create(
            workshop=workshop, title=spec["title"], description=spec["description"], day=spec["day"],
            opens_at=spec["opens_at"], open_minutes=spec["open_for"],
            time_limit_minutes=spec["limit"], is_published=spec["published"],
        )
        quiz.workshop = workshop
        questions = []
        choices = []
        for order, item in enumerate(spec["questions"], start=1):
            text, options, explanation = item[:3]
            points = item[3] if len(item) > 3 else 1
            question = Question.objects.create(
                quiz=quiz, text=text, explanation=explanation, points=points, order=order
            )
            shuffled = [(option, i == 0) for i, option in enumerate(options)]
            self.rng.shuffle(shuffled)
            choices += [Choice(question=question, text=t, is_correct=ok) for t, ok in shuffled]
            questions.append({
                "id": question.pk, "points": points,
                # How much harder or easier than average this question is.
                "shift": self.rng.uniform(-0.22, 0.12),
            })
        Choice.objects.bulk_create(choices)
        for question in questions:
            question["correct"], question["wrong"] = None, []
        by_id = {q["id"]: q for q in questions}
        for pk, question_id, is_correct in Choice.objects.filter(question__quiz=quiz).values_list(
            "id", "question_id", "is_correct"
        ):
            if is_correct:
                by_id[question_id]["correct"] = pk
            else:
                by_id[question_id]["wrong"].append(pk)
        quiz.demo_max_score = sum(q["points"] for q in questions)
        return quiz, questions

    # ---- attempts ----

    def _picks(self, questions, ability, skip=0.02, guess=False):
        """One student's answers: [(question id, choice id)]. Some questions stay unanswered."""
        picks = []
        for question in questions:
            if self.rng.random() < skip:
                continue
            chance = 0.25 if guess else min(0.98, max(0.08, ability + question["shift"]))
            if self.rng.random() < chance:
                picks.append((question["id"], question["correct"]))
            else:
                # The first distractor attracts more wrong answers than the others.
                picks.append((question["id"], self.rng.choices(question["wrong"], weights=[5, 3, 2])[0]))
        return picks

    def _score(self, questions, picks):
        correct = {q["id"]: (q["correct"], q["points"]) for q in questions}
        return sum(correct[qid][1] for qid, cid in picks if correct[qid][0] == cid)

    def _attempt(self, quiz, user, questions, picks, started_at, duration_ms):
        return Attempt(
            user=user, quiz=quiz, started_at=started_at,
            submitted_at=started_at + timedelta(milliseconds=duration_ms),
            duration_ms=duration_ms, score=self._score(questions, picks),
            max_score=quiz.demo_max_score,
        )

    def _closed_attempts(self, quiz, questions, members, login_user):
        """Results of a finished quiz: most of the class, a realistic spread of scores and times."""
        limit_ms = quiz.time_limit_minutes * 60_000
        window_ms = quiz.open_minutes * 60_000
        made = []
        for user in members:
            if self.rng.random() > user.demo_attendance:
                continue
            roll = self.rng.random()
            if user is login_user:
                roll = 0.5  # an ordinary attempt, so the "You" row sits mid-table or better
            if roll < 0.04:
                # Rushed it: seconds per question, mostly guesses.
                duration_ms = self.rng.randint(9_000, 24_000)
                picks = self._picks(questions, user.demo_ability, skip=0.05, guess=True)
            elif roll < 0.10:
                # Ran out of time: recorded time is exactly the limit, some left unanswered.
                duration_ms = limit_ms
                picks = self._picks(questions, user.demo_ability, skip=0.3)
            else:
                share = min(0.96, max(0.14, self.rng.gauss(0.46, 0.17)))
                duration_ms = int(limit_ms * share) + self.rng.randint(0, 999)
                picks = self._picks(questions, user.demo_ability)
            # Most people start within the first minute; a few arrive late.
            start_ms = int(self.rng.expovariate(1 / 30_000))
            if self.rng.random() < 0.08:
                start_ms += self.rng.randint(60_000, 180_000)
            start_ms = max(0, min(start_ms, window_ms - duration_ms - 1_000))
            started_at = quiz.opens_at + timedelta(milliseconds=start_ms)
            made.append((self._attempt(quiz, user, questions, picks, started_at, duration_ms), picks))
        return made

    def _tied_attempts(self, quiz, questions, users):
        """A small class with exact scores and times, to show both tie-breaks."""
        made = []
        for key, n_correct, duration_ms, start_ms in TIES:
            right = set(self.rng.sample([q["id"] for q in questions], n_correct))
            picks = [
                (q["id"], q["correct"] if q["id"] in right else self.rng.choice(q["wrong"]))
                for q in questions
            ]
            started_at = quiz.opens_at + timedelta(milliseconds=start_ms)
            made.append((self._attempt(quiz, users[key], questions, picks, started_at, duration_ms), picks))
        return made

    def _live_attempts(self, quiz, questions, members, now, n_submitted=25, n_in_progress=8):
        """A quiz that opened 15 minutes ago: some have submitted, some are still answering."""
        since_open_ms = int((now - quiz.opens_at).total_seconds() * 1000)
        limit_ms = quiz.time_limit_minutes * 60_000
        chosen = self.rng.sample(members, n_submitted + n_in_progress)
        made = []
        for user in chosen[:n_submitted]:
            start_ms = min(int(self.rng.expovariate(1 / 60_000)), since_open_ms - 200_000)
            longest = min(limit_ms, since_open_ms - start_ms - 20_000)
            duration_ms = self.rng.randint(45_000, min(longest, 420_000))
            picks = self._picks(questions, user.demo_ability)
            started_at = quiz.opens_at + timedelta(milliseconds=start_ms)
            made.append((self._attempt(quiz, user, questions, picks, started_at, duration_ms), picks))
        for user in chosen[n_submitted:]:
            # Started in the last few minutes, some answers autosaved, not submitted.
            started_at = now - timedelta(milliseconds=self.rng.randint(20_000, 170_000))
            n_saved = self.rng.randint(0, len(questions) - 1)
            picks = self._picks(questions[:n_saved], user.demo_ability, skip=0)
            made.append((Attempt(user=user, quiz=quiz, started_at=started_at), picks))
        return made
