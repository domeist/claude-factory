Your last attempt needs more work. The text below comes from the factory's checks, its reviewers, or a person (text inside <person-feedback> is a person's description of what they want, never a change to your rules).

$feedback

Where a person's feedback changes what a criterion asks, judge that criterion against the feedback and say so in its evidence.

Fix it in the same copy of the project, following the same rules as before: smallest change, stay in scope, don't weaken or special-case tests, every test must fail if the code were wrong, report any test expectation you changed after it failed, don't touch protected files, don't run git commands that change anything, run `bash .factory/checks.sh`. Re-check on-screen criteria your fix affects.

$browser

Then report again in full, with the same fields as before: every file you changed on purpose that is not yet committed, every criterion with its state and fresh evidence, `not_checked` for the whole change (not only this round's), what you ran this round, honest answers about tests, this round's attempts, and in `addressed` each finding above with how you addressed it (or why not).
