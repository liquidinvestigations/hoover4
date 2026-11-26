//! Turning user text into a Manticore `MATCH()` argument.
//!
//! Manticore has no parameter binding over the HTTP SQL endpoint, so a `MATCH()`
//! argument crosses two language boundaries at once and each one has its own escape
//! rule:
//!
//! 1. the **SQL string literal** it is wrapped in: `\` and `'` are what could break
//!    out of it, and Manticore wants a **backslash**, not the SQL-standard doubling;
//! 2. the **full-text query expression** living inside that literal, `"`, `(`, `/`,
//!    `~`, `|` and `\` are operators, and an unbalanced or dangling one is a hard error
//!    from the parser rather than an empty result set. Quoting a phrase does not make
//!    its contents inert: `|` and `\` keep their meaning inside one.
//!
//! Every string literal in a Manticore statement comes from this module: a `MATCH()`
//! argument from [`prepare_match_query`], and any other value from
//! [`quoted_manticore_string`]. The SQL-standard quote doubling that ClickHouse and
//! generic SQL libraries use is a syntax error in Manticore (`P01`), so a value with an
//! apostrophe fails the whole statement.
//!
//! The same rules are implemented in Python for the collection-search MCP server
//! (`collection_search_server/backends.py`). Both runtimes talk to the same Manticore
//! and neither may depend on the other being right.

/// Escape a value for a single-quoted Manticore SQL string literal.
///
/// Backslash first, then the quote and the NUL byte. The other order would escape the
/// backslashes that the later passes add. A raw NUL byte is a syntax error in Manticore,
/// and `\0` is accepted.
pub fn escape_manticore_string(value: &str) -> String {
    value.replace('\\', "\\\\").replace('\'', "\\'").replace('\0', "\\0")
}

/// [`escape_manticore_string`] wrapped in the single quotes it is escaped for, ready to
/// interpolate into a statement.
pub fn quoted_manticore_string(value: &str) -> String {
    format!("'{}'", escape_manticore_string(value))
}

/// Manticore's boolean/proximity keywords. They are not search terms, so they do not
/// count when deciding whether a query has anything positive to match on, and a `/`
/// directly after one is that operator's distance argument rather than a stray slash.
const MATCH_KEYWORDS: &[&str] =
    &["AND", "OR", "NOT", "MAYBE", "NEAR", "NOTNEAR", "SENTENCE", "PARAGRAPH", "ZONE", "ZONESPAN"];

/// A `MATCH()` expression that cannot be repaired into something searchable.
///
/// The message is shown to whoever typed the query, so it says what to do about it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct MatchQueryError(pub String);

impl std::fmt::Display for MatchQueryError {
    fn fmt(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        f.write_str(&self.0)
    }
}

impl std::error::Error for MatchQueryError {}

/// The result of turning free text into a `MATCH()` expression.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct PreparedMatch {
    /// Escaped and ready to interpolate into a single-quoted Manticore string literal.
    pub expr: String,
    /// What was silently fixed, so a caller can say so rather than return a surprise.
    pub repairs: Vec<String>,
}

impl PreparedMatch {
    /// The expression wrapped in the single quotes it is escaped for.
    pub fn quoted(&self) -> String {
        format!("'{}'", self.expr)
    }
}

/// One token of [`rewrite_boolean_words`]: its byte range in the query.
struct WordToken {
    start: usize,
    end: usize,
}

/// Split a query into tokens for [`rewrite_boolean_words`]. Whitespace separates tokens,
/// `(` and `)` outside quotes are tokens of their own, and a quoted run, closed or not,
/// stays inside the token that holds it.
fn boolean_word_tokens(query: &str) -> Vec<WordToken> {
    let mut tokens = Vec::new();
    let mut start: Option<usize> = None;
    let mut in_phrase = false;
    for (i, c) in query.char_indices() {
        if c == '"' {
            in_phrase = !in_phrase;
            start.get_or_insert(i);
            continue;
        }
        if in_phrase {
            continue;
        }
        if c.is_whitespace() || c == '(' || c == ')' {
            if let Some(s) = start.take() {
                tokens.push(WordToken { start: s, end: i });
            }
            if c != '(' && c != ')' {
                continue;
            }
            tokens.push(WordToken { start: i, end: i + 1 });
            continue;
        }
        start.get_or_insert(i);
    }
    if let Some(s) = start {
        tokens.push(WordToken { start: s, end: query.len() });
    }
    tokens
}

/// Read the words `OR`, `AND` and `NOT` as the operators they are in a Boolean search.
///
/// Manticore reads these words as ordinary search terms, so `a OR b` finds only a text
/// that holds all three words. The rule: `OR` between two terms becomes `|`, a bare
/// `AND` is dropped because every word must occur anyway, and `NOT x` becomes `-x`. An
/// `OR` or `NOT` with no term on the needed side is dropped. A `from:` or `to:` prefix of
/// a word is dropped and the word stays. Only the upper-case words
/// are operators, and nothing inside double quotes changes. Each operator token is
/// replaced in place and the rest of the text is kept as it is, so `"a b"~3` and an
/// unbalanced quote reach the later passes unchanged.
///
/// The Python copy is `_rewrite_boolean_words` in
/// `collection_search_server/backends.py`. The two copies are one rule and change in
/// one patch.
fn rewrite_boolean_words(query: &str) -> (String, Vec<String>) {
    let tokens = boolean_word_tokens(query);
    let text = |t: &WordToken| &query[t.start..t.end];
    let is_term = |s: &str| !matches!(s, "OR" | "AND" | "NOT" | "|" | "(" | ")");
    let (mut or_read, mut and_dropped, mut not_read, mut stray) = (0usize, 0usize, 0usize, 0usize);
    let mut prefix_dropped = 0usize;
    let mut out = String::with_capacity(query.len());
    // The last token written to the output, for the left side of an `OR`.
    let mut last_written: Option<String> = None;
    let mut join_next = false;
    let mut cursor = 0usize;
    for (i, token) in tokens.iter().enumerate() {
        let gap = &query[cursor..token.start];
        if !join_next {
            out.push_str(gap);
        }
        join_next = false;
        cursor = token.end;
        let word = text(token);
        let next = tokens.get(i + 1).map(text);
        let written = match word {
            "AND" => {
                and_dropped += 1;
                None
            }
            "OR" => {
                let before = last_written.as_deref().is_some_and(|w| is_term(w) || w == ")");
                let after = next.is_some_and(|w| is_term(w) || w == "(");
                if before && after {
                    or_read += 1;
                    Some("|")
                } else {
                    stray += 1;
                    None
                }
            }
            "NOT" => {
                if next.is_some_and(|w| is_term(w) || w == "(") {
                    not_read += 1;
                    join_next = true;
                    Some("-")
                } else {
                    stray += 1;
                    None
                }
            }
            other => match without_address_prefix(other) {
                Some(word) => {
                    prefix_dropped += 1;
                    Some(word)
                }
                None => Some(other),
            },
        };
        if let Some(w) = written {
            out.push_str(w);
            if w != "-" {
                last_written = Some(w.to_string());
            }
        }
    }
    out.push_str(&query[cursor..]);
    let mut repairs = Vec::new();
    if or_read > 0 {
        repairs.push(format!("read {or_read} OR as |, because OR is an ordinary word in a search"));
    }
    if and_dropped > 0 {
        repairs.push(format!("dropped {and_dropped} AND, because every word of a query must occur anyway"));
    }
    if not_read > 0 {
        repairs.push(format!("read {not_read} NOT x as -x, because NOT is an ordinary word in a search"));
    }
    if stray > 0 {
        repairs.push(format!("dropped {stray} OR or NOT with no word on one side"));
    }
    if prefix_dropped > 0 {
        repairs.push(format!(
            "dropped {prefix_dropped} from: or to: and kept the word after it, because a search has no from or to field"
        ));
    }
    (out, repairs)
}

/// The prefixes of a word that a model writes for the sender or the recipient of an email.
/// A search has no such field, so the prefix goes and the word stays.
const ADDRESS_PREFIXES: [&str; 2] = ["from:", "to:"];

/// The word after a `from:` or `to:` prefix, in any case, or `None` when the word has no
/// such prefix or nothing after it. The Python copy is `_without_address_prefix` in
/// `collection_search_server/backends.py`.
fn without_address_prefix(word: &str) -> Option<&str> {
    ADDRESS_PREFIXES.iter().find_map(|prefix| {
        let head = word.get(..prefix.len())?;
        (head.eq_ignore_ascii_case(prefix) && word.len() > prefix.len()).then(|| &word[prefix.len()..])
    })
}

/// Drop a dangling `"`. An unbalanced quote is `syntax error, unexpected $end`.
fn balance_quotes(query: &str) -> (String, Vec<String>) {
    if query.matches('"').count() % 2 == 0 {
        return (query.to_string(), Vec::new());
    }
    let cut = query.rfind('"').expect("odd count implies at least one");
    let mut out = String::with_capacity(query.len() - 1);
    out.push_str(&query[..cut]);
    out.push_str(&query[cut + 1..]);
    (out, vec![r#"dropped an unbalanced ": a phrase search needs both quotes"#.to_string()])
}

/// Close or drop unbalanced `(`. Same `unexpected $end` failure as a stray quote.
///
/// A missing `)` is closed rather than dropped, because `(test | document` is a complete
/// thought with a typo in it and `(test | document)` is what was meant. A surplus `)`
/// has no such reading and is removed.
///
/// Parens inside a phrase are not counted here. The next pass keeps balanced groups
/// and removes unmatched brackets. Counting them instead would put the
/// repair outside the quotes it was trying to fix. An entity value like `Rule 20.4(c`
/// is searched for as the phrase `"Rule 20.4(c"`, and closing that `(` appends the `)`
/// after the closing quote, a syntax error built by the code meant to prevent one. This
/// runs after [`balance_quotes`], so the scan can never end mid-phrase.
fn balance_parens(query: &str) -> (String, Vec<String>) {
    let mut out = String::with_capacity(query.len());
    let mut depth = 0usize;
    let mut dropped = 0usize;
    let mut in_phrase = false;
    for c in query.chars() {
        if c == '"' {
            in_phrase = !in_phrase;
        } else if !in_phrase {
            match c {
                '(' => depth += 1,
                ')' => {
                    if depth == 0 {
                        dropped += 1;
                        continue;
                    }
                    depth -= 1;
                }
                _ => {}
            }
        }
        out.push(c);
    }
    let mut repairs = Vec::new();
    if dropped > 0 {
        repairs.push(format!("dropped {dropped} unmatched ')'"));
    }
    if depth > 0 {
        repairs.push(format!("added {depth} missing ')' to close the grouping"));
    }
    out.push_str(&")".repeat(depth));
    (out, repairs)
}

/// Keep balanced groups inside a phrase and remove stray operator characters.
///
/// A pipe inside a balanced group remains an OR operator. An unmatched bracket or
/// a pipe outside a group becomes a word separator. Backslash handling stays unchanged.
/// Outside a phrase, `/` and `~` remain only after a phrase or a distance keyword.
fn neutralise_stray_operators(query: &str) -> (String, Vec<String>) {
    let chars: Vec<char> = query.chars().collect();
    let mut allowed = std::collections::HashSet::new();
    let mut stack = Vec::new();
    for (i, &c) in chars.iter().enumerate() {
        match c {
            '"' => stack.clear(),
            '(' => stack.push(i),
            ')' => {
                if let Some(start) = stack.pop() {
                    allowed.insert(start);
                    allowed.insert(i);
                    for j in start + 1..i {
                        if chars[j] == '|' {
                            allowed.insert(j);
                        }
                    }
                }
            }
            _ => {}
        }
    }
    let mut out = String::with_capacity(query.len());
    let mut in_phrase = false;
    let mut word = String::new();
    let mut stray = 0usize;
    for (i, &c) in chars.iter().enumerate() {
        if c == '"' {
            in_phrase = !in_phrase;
            word.clear();
            out.push(c);
            continue;
        }
        if in_phrase {
            match c {
                '|' | '(' | ')' if !allowed.contains(&i) => {
                    stray += 1;
                    out.push(' ');
                }
                '\\' => stray += 1,
                _ => out.push(c),
            }
            continue;
        }
        if c == '/' || c == '~' {
            // The distance/quorum argument of the phrase or keyword just closed.
            let attached = matches!(chars[..i].iter().rev().find(|c| !c.is_whitespace()), Some('"'))
                || (c == '/' && MATCH_KEYWORDS.contains(&word.to_uppercase().as_str()));
            if attached {
                out.push(c);
            } else {
                stray += 1;
                out.push(' ');
            }
            word.clear();
            continue;
        }
        if c.is_whitespace() {
            word.clear();
        } else {
            word.push(c);
        }
        out.push(c);
    }
    let repairs = if stray > 0 {
        vec![format!("neutralised {stray} operator character that cannot stand where it was")]
    } else {
        Vec::new()
    };
    (out, repairs)
}

/// How a builder reads `@` and bare words.
#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MatchMode {
    /// `@field` at the start of a term selects a field. An `@` after a letter or a digit
    /// stays inside its term, so an address is one term.
    Fields,
    /// Every `@` is literal text. The main search box has no field selector.
    Literal,
    /// Every `@` is literal text, and a bare word of `min_infix` or more characters gets a
    /// `*` before and after it, so it matches part of a name. A shorter word matches a
    /// whole word, because a shorter infix matches nothing.
    Names { min_infix: usize },
}

/// One token of a repaired query. A phrase keeps its quotes and its `~N` or `/N`.
#[derive(Debug, Clone, PartialEq, Eq)]
enum Token {
    Word(String),
    Phrase(String),
    Open,
    Close,
    Pipe,
    /// `-` or `!` before a term, a phrase or a group.
    Not(char),
}

impl Token {
    /// The token can end an operand, so a `|` can follow it.
    fn ends_operand(&self) -> bool {
        matches!(self, Token::Word(_) | Token::Phrase(_) | Token::Close)
    }

    /// The token can start an operand, so a `|` can come before it.
    fn starts_operand(&self) -> bool {
        matches!(self, Token::Word(_) | Token::Phrase(_) | Token::Open | Token::Not(_))
    }
}

/// Split a repaired query into tokens. The quotes are balanced, because
/// [`balance_quotes`] ran first.
fn tokens(query: &str) -> Vec<Token> {
    let chars: Vec<char> = query.chars().collect();
    let mut out = Vec::new();
    let mut word = String::new();
    let flush = |word: &mut String, out: &mut Vec<Token>| {
        if !word.is_empty() {
            out.push(Token::Word(std::mem::take(word)));
        }
    };
    let mut i = 0;
    while i < chars.len() {
        let c = chars[i];
        match c {
            '"' => {
                flush(&mut word, &mut out);
                let mut phrase = String::from('"');
                i += 1;
                while i < chars.len() && chars[i] != '"' {
                    phrase.push(chars[i]);
                    i += 1;
                }
                phrase.push('"');
                // The distance or quorum argument of the phrase, `"a b"~3` or `"a b c"/2`.
                let mut j = i + 1;
                while j < chars.len() && chars[j].is_whitespace() {
                    j += 1;
                }
                if j < chars.len() && (chars[j] == '~' || chars[j] == '/') {
                    phrase.push(chars[j]);
                    j += 1;
                    while j < chars.len() && !chars[j].is_whitespace() && !"()|\"".contains(chars[j]) {
                        phrase.push(chars[j]);
                        j += 1;
                    }
                    i = j - 1;
                }
                out.push(Token::Phrase(phrase));
            }
            '(' | ')' | '|' => {
                flush(&mut word, &mut out);
                out.push(match c {
                    '(' => Token::Open,
                    ')' => Token::Close,
                    _ => Token::Pipe,
                });
            }
            '-' | '!' if word.is_empty() => out.push(Token::Not(c)),
            c if c.is_whitespace() => flush(&mut word, &mut out),
            c => word.push(c),
        }
        i += 1;
    }
    flush(&mut word, &mut out);
    out
}

/// Whether a word is a keyword operator of Manticore, for example `NEAR/3` or `MAYBE`.
fn is_keyword(word: &str) -> bool {
    let head = word.split('/').next().unwrap_or(word);
    MATCH_KEYWORDS.contains(&head) || (!word.is_empty() && word.chars().all(|c| c == '<'))
}

/// Whether a word can match a row: it holds a letter or a digit, and it is not a keyword
/// operator or, with field selectors, a field name.
fn word_matches(word: &str, mode: MatchMode) -> bool {
    let word = word.trim_matches(|c| "/~^=*$".contains(c));
    let head = word.split('/').next().unwrap_or(word).to_uppercase();
    if MATCH_KEYWORDS.contains(&head.as_str()) || (mode == MatchMode::Fields && word.starts_with('@')) {
        return false;
    }
    word.chars().any(|c| c.is_alphanumeric())
}

/// Check the alternatives and the negations of a repaired query.
///
/// Every `|` needs an operand on each side. Manticore rejects a query built only from
/// negations: `-zzz` alone is `query is non-computable (single NOT operator)`, an error
/// rather than an empty result. A word, or a phrase with a letter or a digit, matches
/// when no `-` or `!` applies to it or to a group that holds it.
fn check_operands(tokens: &[Token], mode: MatchMode) -> Result<(), MatchQueryError> {
    for (i, token) in tokens.iter().enumerate() {
        if *token == Token::Pipe {
            let before = i.checked_sub(1).and_then(|k| tokens.get(k)).is_some_and(Token::ends_operand);
            let after = tokens.get(i + 1).is_some_and(Token::starts_operand);
            if !before || !after {
                return Err(MatchQueryError(
                    "an alternative needs a word on each side of the |, for example 'invoice | report'".to_string(),
                ));
            }
        }
    }
    // The negation of each open group, and the negation that waits for the next operand.
    let mut groups: Vec<bool> = Vec::new();
    let mut pending = false;
    let mut matches = false;
    for token in tokens {
        let negated = pending || groups.last().copied().unwrap_or(false);
        match token {
            Token::Not(_) => {
                pending = true;
                continue;
            }
            Token::Open => groups.push(negated),
            Token::Close => {
                groups.pop();
            }
            Token::Pipe => {}
            Token::Word(word) => matches |= !negated && word_matches(word, mode),
            Token::Phrase(phrase) => matches |= !negated && phrase.chars().any(|c| c.is_alphanumeric()),
        }
        pending = false;
    }
    if !matches {
        return Err(MatchQueryError(
            "query only excludes terms; Manticore cannot run a search made of \
             negations alone. Add at least one word to search for, e.g. \
             'contract -draft' rather than '-draft'."
                .to_string(),
        ));
    }
    Ok(())
}

/// Whether a name search gives `word` a `*` on each side. A keyword operator, a word of
/// fewer than `min_infix` characters, and a word with its own wildcard, escape or anchor
/// stay as written.
fn takes_infix(word: &str, min_infix: usize) -> bool {
    !is_keyword(word)
        && word.chars().count() >= min_infix
        && !word.contains(['*', '?', '%', '~', '/', '\\'])
        && !word.starts_with(['=', '^'])
        && !word.ends_with('$')
}

/// The text of `tokens` with each bare word of a name search wrapped in `*`.
fn name_query(tokens: &[Token], min_infix: usize) -> String {
    let mut out = String::new();
    let mut glue = true;
    for token in tokens {
        if !glue && *token != Token::Close {
            out.push(' ');
        }
        glue = false;
        match token {
            Token::Word(word) if takes_infix(word, min_infix) => {
                out.push('*');
                out.push_str(word);
                out.push('*');
            }
            Token::Word(text) | Token::Phrase(text) => out.push_str(text),
            Token::Open => {
                out.push('(');
                glue = true;
            }
            Token::Close => out.push(')'),
            Token::Pipe => out.push('|'),
            Token::Not(c) => {
                out.push(*c);
                glue = true;
            }
        }
    }
    out
}

/// Escape each literal `@` once, in phrases too, so Manticore does not read the text after
/// it as a field name. An `@` after a `\` is escaped already. With field selectors, an `@`
/// at the start of a term keeps its query meaning, and only an `@` after a letter, a digit
/// or `_` is escaped.
fn escape_at(query: &str, mode: MatchMode) -> String {
    let mut out = String::with_capacity(query.len());
    let mut previous: Option<char> = None;
    for c in query.chars() {
        if c == '@' && previous != Some('\\') {
            let literal = match mode {
                MatchMode::Fields => previous.is_some_and(|p| p.is_alphanumeric() || p == '_'),
                MatchMode::Literal | MatchMode::Names { .. } => true,
            };
            if literal {
                out.push('\\');
            }
        }
        out.push(c);
        previous = Some(c);
    }
    out
}

/// Turn caller text into a `MATCH()` expression, repairing what can be repaired.
///
/// Operators are **passed through** rather than stripped: `"exact phrase"`, `-exclude`,
/// `term*`, `a | b`, `^start`, `=exact` and `NEAR/3` are what a caller uses Manticore's
/// extended syntax for. What this heads off instead are the shapes that come back as a
/// parser error the user cannot act on:
///
/// * an unbalanced `"` or `(`: `syntax error, unexpected $end`
/// * a stray `/` or `~`, `P08: syntax error, unexpected '/'`
/// * a query with no positive term, `non-computable (single NOT operator)`
/// * an empty query, `MATCH('')` is not an error at all, which is worse: it matches
///   **every row** in the shard. A caller that means "everything" must say so by not
///   calling this.
///
/// Escaping stays last: the SQL literal is a separate concern from the query language
/// living inside it, and running the repair pass over already-escaped text would count
/// the escape backslashes as content.
///
/// The words `OR`, `AND` and `NOT` are read first, by [`rewrite_boolean_words`], and
/// each rewrite is one line of `repairs`.
pub fn prepare_match_query(query: &str) -> Result<PreparedMatch, MatchQueryError> {
    prepare_match_text(query, MatchMode::Fields)
}

/// [`prepare_match_query`] with the `@` and word rules of `mode`.
///
/// The repairs are the same in every mode. A single `|` at the end, after a complete
/// operand, is dropped, so `invoice |` searches `invoice`. A `|` without an operand on
/// each side elsewhere is an error.
pub fn prepare_match_text(query: &str, mode: MatchMode) -> Result<PreparedMatch, MatchQueryError> {
    if query.trim().is_empty() {
        return Err(MatchQueryError("query is empty".to_string()));
    }

    let (cleaned, mut repairs) = rewrite_boolean_words(query);
    if !matches!(mode, MatchMode::Names { .. }) {
        if let Some(notice) = common::search_query::short_infix_notice(query) {
            repairs.push(notice.to_string());
        }
    }
    let (cleaned, quote_repairs) = balance_quotes(&cleaned);
    repairs.extend(quote_repairs);
    let (cleaned, paren_repairs) = balance_parens(&cleaned);
    let (cleaned, operator_repairs) = neutralise_stray_operators(&cleaned);
    repairs.extend(paren_repairs);
    repairs.extend(operator_repairs);

    let mut cleaned = cleaned.split_whitespace().collect::<Vec<_>>().join(" ");
    let mut parts = tokens(&cleaned);
    if parts.len() >= 2 && parts[parts.len() - 1] == Token::Pipe && parts[parts.len() - 2].ends_operand() {
        parts.pop();
        cleaned = cleaned.trim_end().strip_suffix('|').unwrap_or(&cleaned).trim_end().to_string();
        repairs.push("dropped the | at the end, because an alternative needs a word after it".to_string());
    }
    if parts.is_empty() {
        return Err(MatchQueryError("query has no searchable terms".to_string()));
    }
    check_operands(&parts, mode)?;
    if let MatchMode::Names { min_infix } = mode {
        cleaned = name_query(&parts, min_infix);
    }
    let cleaned = escape_at(&cleaned, mode);
    Ok(PreparedMatch { expr: escape_manticore_string(&cleaned), repairs })
}

#[cfg(test)]
mod tests {
    use super::*;

    /// The whole reason this module exists: Manticore rejects the SQL-standard doubling
    /// that generic SQL quoting emits.
    #[test]
    fn alternatives_and_notnear_keep_their_syntax() {
        for query in [r#""(test | sample) document""#, r#""(test | sample) document"~10"#,
                      r#""(test | sample) document"/2"#, "test NOTNEAR/5 document",
                      "dasovi?h", "dasovic%", "skilling << resigned"] {
            assert_eq!(prepared(query), query);
        }
        let raw = prepare_match_query(r"jeff.dasovich\@enron.com").unwrap();
        assert_eq!(raw.expr, r"jeff.dasovich\\@enron.com");
        assert!(raw.repairs.is_empty());
        // The phrase repair drops the `\`, and the `@` escape after it puts it back once.
        let phrase = prepare_match_query(r#""jeff.dasovich\@enron.com""#).unwrap();
        assert_eq!(phrase.expr, r#""jeff.dasovich\\@enron.com""#);
        assert_eq!(phrase.repairs, ["neutralised 1 operator character that cannot stand where it was"]);
    }

    #[test]
    fn a_quote_is_escaped_with_a_backslash_never_by_doubling() {
        assert_eq!(escape_manticore_string("it's"), r"it\'s");
        assert_eq!(quoted_manticore_string("it's"), r"'it\'s'");
        assert!(!escape_manticore_string("it's").contains("''"));
    }

    #[test]
    fn the_backslash_pass_runs_before_the_quote_pass() {
        // Reversed, the `\` introduced by the quote pass would be doubled again and the
        // quote would arrive at Manticore unescaped.
        assert_eq!(escape_manticore_string(r"a\b"), r"a\\b");
        assert_eq!(escape_manticore_string(r"a\'b"), r"a\\\'b");
    }

    #[test]
    fn a_nul_byte_travels_as_an_escape() {
        assert_eq!(escape_manticore_string("a\0b"), r"a\0b");
        assert_eq!(escape_manticore_string("a\\\0b"), r"a\\\0b");
    }

    fn prepared(query: &str) -> String {
        prepare_match_query(query).unwrap().expr
    }

    #[test]
    fn an_apostrophe_survives_as_content() {
        assert_eq!(prepared("it's a test"), r"it\'s a test");
    }

    #[test]
    fn a_dangling_quote_is_dropped() {
        let p = prepare_match_query(r#"say"hi"#).unwrap();
        assert_eq!(p.expr, "sayhi");
        assert_eq!(p.repairs.len(), 1);
    }

    #[test]
    fn a_balanced_phrase_is_left_alone() {
        assert_eq!(prepared(r#""exact phrase" other"#), r#""exact phrase" other"#);
        assert!(prepare_match_query(r#""exact phrase""#).unwrap().repairs.is_empty());
    }

    #[test]
    fn unbalanced_parens_are_closed_or_dropped() {
        assert_eq!(prepared("(test | document"), "(test | document)");
        assert_eq!(prepared("test | document)"), "test | document");
    }

    /// Quoting does not make a phrase's contents inert. Each of these was run against a
    /// live Manticore in both spellings: with the character it is `P08: syntax error`,
    /// without it the phrase matches. Every shape here comes straight out of the corpus.
    /// NER emits legal citations, menu paths and Windows paths, and the entities panel
    /// searches each value as a phrase.
    #[test]
    fn the_operators_that_keep_their_meaning_inside_a_phrase_are_neutralised() {
        assert_eq!(prepared(r#""Rule 20.4(c""#), r#""Rule 20.4 c""#);
        assert_eq!(prepared(r#""a) b""#), r#""a  b""#.replace("  ", " "));
        assert_eq!(prepared(r#""File | New""#), r#""File New""#);
        // A trailing `\` escapes the phrase's own closing quote: `unexpected $end`.
        assert_eq!(prepared(r#""Shared\ PhotoEd\""#), r#""Shared PhotoEd""#);
    }

    /// …while outside a phrase every one of them is a real operator and must survive.
    #[test]
    fn the_same_operators_outside_a_phrase_are_left_alone() {
        assert_eq!(prepared("a | b"), "a | b");
        assert_eq!(prepared("(a | b)"), "(a | b)");
        assert_eq!(prepared(r#"("exact phrase" | other"#), r#"("exact phrase" | other)"#);
    }

    #[test]
    fn a_stray_slash_or_tilde_becomes_a_separator() {
        assert_eq!(prepared("3/4"), "3 4");
        assert_eq!(prepared("a~2"), "a 2");
        assert_eq!(prepared("path/to/file"), "path to file");
    }

    #[test]
    fn the_phrase_operators_keep_their_argument() {
        assert_eq!(prepared(r#""hello world"~3"#), r#""hello world"~3"#);
        assert_eq!(prepared(r#""one two three"/2"#), r#""one two three"/2"#);
        assert_eq!(prepared("NEAR/3 contract"), "NEAR/3 contract");
        // Inside a phrase both are literal text.
        assert_eq!(prepared(r#""3/4 cup""#), r#""3/4 cup""#);
    }

    #[test]
    fn a_negation_only_query_is_an_error_not_a_500() {
        // Manticore answers `non-computable (single NOT operator)` to all of these.
        for bad in ["!a", "-draft", "!a !b", "-a -b"] {
            assert!(prepare_match_query(bad).is_err(), "should reject {bad:?}");
        }
        // …but a negation with something to subtract from is a real query.
        assert_eq!(prepared("contract -draft"), "contract -draft");
        assert_eq!(prepared("a !b"), "a !b");
    }

    #[test]
    fn an_empty_query_is_an_error_because_it_would_match_everything() {
        assert!(prepare_match_query("").is_err());
        assert!(prepare_match_query("   ").is_err());
        assert!(prepare_match_query("\"\"").is_err());
    }

    #[test]
    fn a_phrase_counts_as_a_positive_term() {
        assert_eq!(prepared(r#""annual report" -draft"#), r#""annual report" -draft"#);
    }

    #[test]
    fn whitespace_is_trimmed_and_collapsed() {
        assert_eq!(prepared("  a   b  "), "a b");
    }

    /// The rewrite of `OR`, `AND` and `NOT`. The Python copy in
    /// `collection_search_server/tests/test_backends_rewrite.py` holds the same table,
    /// and the two tables change in one patch. The output is the text before the escape.
    const OR_LINE: &str = "read 1 OR as |, because OR is an ordinary word in a search";
    const AND_LINE: &str = "dropped 1 AND, because every word of a query must occur anyway";
    const NOT_LINE: &str = "read 1 NOT x as -x, because NOT is an ordinary word in a search";
    const STRAY_LINE: &str = "dropped 1 OR or NOT with no word on one side";
    const PREFIX_LINE: &str =
        "dropped 1 from: or to: and kept the word after it, because a search has no from or to field";
    const PREFIX_2_LINE: &str =
        "dropped 2 from: or to: and kept the word after it, because a search has no from or to field";

    #[test]
    fn the_boolean_words_are_read_as_operators() {
        let table: &[(&str, &str, &[&str])] = &[
            (r#"JoeBWilkinson@cs.com OR "Joe B Wilkinson""#, r#"JoeBWilkinson@cs.com | "Joe B Wilkinson""#, &[OR_LINE]),
            ("LJM AND Raptor", "LJM Raptor", &[AND_LINE]),
            ("water NOT draft", "water -draft", &[NOT_LINE]),
            ("(a OR b) AND c", "(a | b) c", &[OR_LINE, AND_LINE]),
            (r#""cats OR dogs""#, r#""cats OR dogs""#, &[]),
            ("water or sewage", "water or sewage", &[]),
            ("OR water", "water", &[STRAY_LINE]),
            ("a OR OR b", "a | b", &[OR_LINE, STRAY_LINE]),
            (r#""a b"~3 OR c"#, r#""a b"~3 | c"#, &[OR_LINE]),
            (r#"a OR "b"#, r#"a | "b"#, &[OR_LINE]),
            ("from:jeff.dasovich@enron.com talking", "jeff.dasovich@enron.com talking", &[PREFIX_LINE]),
            (r#"To:"Joe Wilkinson" OR from:kean"#, r#""Joe Wilkinson" | kean"#, &[OR_LINE, PREFIX_2_LINE]),
            (r#""from:x" to: from"#, r#""from:x" to: from"#, &[]),
        ];
        for (input, want, want_repairs) in table {
            let (got, repairs) = rewrite_boolean_words(input);
            assert_eq!(got.split_whitespace().collect::<Vec<_>>().join(" "), *want, "for {input:?}");
            assert_eq!(repairs, want_repairs.iter().map(|s| s.to_string()).collect::<Vec<_>>(), "for {input:?}");
        }
        assert_eq!(
            prepare_match_query("NOT"),
            Err(MatchQueryError("query has no searchable terms".to_string()))
        );
        // The rewrite runs first, so its lines come before the repairs of the later passes.
        let p = prepare_match_query(r#"a OR "b"#).unwrap();
        assert_eq!(p.expr, "a | b");
        assert_eq!(p.repairs[0], OR_LINE);
        assert_eq!(p.repairs.len(), 2);
    }

    #[test]
    fn the_search_box_reads_every_at_as_text_and_checks_alternatives() {
        let literal = |q: &str| prepare_match_text(q, MatchMode::Literal).map(|p| p.expr);
        assert_eq!(literal("@foo report").unwrap(), r"\\@foo report");
        assert_eq!(literal(r#""jeff@enron.com""#).unwrap(), r#""jeff\\@enron.com""#);
        assert_eq!(literal(r"jeff\@enron.com").unwrap(), r"jeff\\@enron.com");
        assert_eq!(literal("invoice |").unwrap(), "invoice");
        assert_eq!(literal("invoice|").unwrap(), "invoice");
        assert_eq!(literal("(a | b) c").unwrap(), "(a | b) c");
        for bad in ["| report", "a | | b", "|", r#"-"annual report""#, "-(a | b)", "!(a | b)"] {
            assert!(literal(bad).is_err(), "should refuse {bad:?}");
        }
        assert_eq!(literal("memo -(a | b)").unwrap(), "memo -(a | b)");
    }

    #[test]
    fn an_address_is_not_read_as_a_field_name() {
        let prepared = prepare_match_query("JoeBWilkinson@cs.com").unwrap();
        assert_eq!(prepared.expr, r"JoeBWilkinson\\@cs.com");
        assert_eq!(prepare_match_query("@page_text contract").unwrap().expr,
                   "@page_text contract");
    }

    /// The characters measured against a live Manticore as breaking the extended
    /// syntax. Every one of them must now produce something the parser accepts, or a
    /// typed error, never a string that reaches Manticore and errors there.
    #[test]
    fn every_known_breaking_character_is_handled() {
        for (input, expected) in [
            ("it's", Some(r"it\'s")),
            ("3/4", Some("3 4")),
            (r#"say"hi"#, Some("sayhi")),
            ("a~2", Some("a 2")),
            ("computer", Some("computer")),
            ("!a", None),
        ] {
            match (prepare_match_query(input), expected) {
                (Ok(p), Some(want)) => assert_eq!(p.expr, want, "for {input:?}"),
                (Err(_), None) => {}
                (got, want) => panic!("for {input:?}: got {got:?}, wanted {want:?}"),
            }
        }
    }
}
