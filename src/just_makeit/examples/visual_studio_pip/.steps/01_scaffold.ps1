irm https://just-buildit.github.io/just-makeit/install.ps1 | iex
jm new my_vs
cd my_vs
jm object scale --state factor:double:2.0 --arg-type double --return-type double
