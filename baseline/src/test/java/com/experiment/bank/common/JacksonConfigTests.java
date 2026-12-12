package com.experiment.bank.common;

import static org.assertj.core.api.Assertions.assertThat;
import static org.assertj.core.api.Assertions.assertThatThrownBy;

import org.junit.jupiter.api.Test;
import org.junit.jupiter.params.ParameterizedTest;
import org.junit.jupiter.params.provider.ValueSource;
import org.springframework.beans.factory.annotation.Autowired;
import org.springframework.boot.autoconfigure.ImportAutoConfiguration;
import org.springframework.boot.jackson.autoconfigure.JacksonAutoConfiguration;
import org.springframework.boot.test.context.SpringBootTest;
import tools.jackson.core.JacksonException;
import tools.jackson.databind.json.JsonMapper;

/**
 * ARC-27: application.properties와 JacksonConfig를 적용한 JsonMapper가
 * API.md §2.1(문자열 필드)·§2.2(금액) 형식만 받아들이는지 확인한다. DB 없이 Jackson 설정만 띄운다.
 */
@SpringBootTest(classes = JacksonConfig.class)
@ImportAutoConfiguration(JacksonAutoConfiguration.class)
class JacksonConfigTests {

	record Body(Long amount, String username) {
	}

	@Autowired
	private JsonMapper jsonMapper;

	private Body read(String json) {
		return jsonMapper.readValue(json, Body.class);
	}

	@Test
	void acceptsIntegerAmountAndStringField() {
		Body body = read("{\"amount\": 100, \"username\": \"alice\"}");
		assertThat(body.amount()).isEqualTo(100L);
		assertThat(body.username()).isEqualTo("alice");
	}

	@Test
	void ignoresUndefinedFields() {
		assertThat(read("{\"amount\": 1, \"unknown\": true}").amount()).isEqualTo(1L);
	}

	@Test
	void keepsNullAndMissingAmountAsNull() {
		assertThat(read("{\"amount\": null}").amount()).isNull();
		assertThat(read("{}").amount()).isNull();
	}

	@ParameterizedTest
	@ValueSource(strings = {"1.0", "1.5", "1e3", "\"100\"", "true", "9223372036854775808"})
	void rejectsNonIntegerAmount(String amount) {
		assertThatThrownBy(() -> read("{\"amount\": " + amount + "}")).isInstanceOf(JacksonException.class);
	}

	@ParameterizedTest
	@ValueSource(strings = {"123", "1.5", "true"})
	void rejectsNonStringTextField(String username) {
		assertThatThrownBy(() -> read("{\"username\": " + username + "}")).isInstanceOf(JacksonException.class);
	}

}
