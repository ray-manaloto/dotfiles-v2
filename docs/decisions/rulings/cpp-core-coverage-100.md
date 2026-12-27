---
type: Owner Ruling
title: "All C++ work: ut tests and 100% line coverage"
description: "Owner ruling for cpp-core: line coverage floor 1.0 (100%), tests in the ut library glaze uses; recorded in cpp-core 67186ec."
tags: [ruling, cpp-core, testing]
status: active
---

Owner, 2026-11-12 ~22:15 CST, answer to a question-tool prompt in the cpp-core OpenCode session (ses_e3729a987ffe51fqFeGSzfpfIs, ~/.local/share/opencode/opencode.db, session_message), verbatim: "option 1 / code coverage should always be at 100% / using the ut unit testing library that glaze uses". Codified in cpp-core commit 67186ec ("Codify the coverage ruling: 100%, always, on the ut suite").

- Code coverage should always be at 100%, with tests written in the ut unit-testing library that glaze uses.
- acceptance.json `coverage.percent` is a floor of 1.0, not a ratchet. 100% means every instrumented, non-excluded line of the library, application and module code runs at least once in the coverage run. It does not cover branch coverage, vcpkg or system code, the tests themselves, or consteval bodies that only exist at compile time.
- The other deferred metrics (runtime cost, binary size, sanitizers) keep the ratchet rule until ruled on.
- The gate itself is part of the parked build plan; this sets the standard it will be held to.
- **Scope widened 2026-11-13 (owner, chief-of-staff tab): "ut + 100% coverage is universal is mandatory for all c++ work".** Every C++ project uses ut and the 100% line-coverage floor.
