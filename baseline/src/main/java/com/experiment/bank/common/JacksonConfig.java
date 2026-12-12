package com.experiment.bank.common;

import org.springframework.boot.jackson.autoconfigure.JsonMapperBuilderCustomizer;
import org.springframework.context.annotation.Bean;
import org.springframework.context.annotation.Configuration;
import tools.jackson.databind.cfg.CoercionAction;
import tools.jackson.databind.cfg.CoercionInputShape;
import tools.jackson.databind.type.LogicalType;

/**
 * 문자열 필드가 숫자·불리언을 문자열로 바꿔 받아들이지 않게 한다 (docs/ARCHITECTURE.md ARC-27 ②).
 * 정수 필드의 강제 변환 금지(ARC-27 ①)는 application.properties에 있다.
 */
@Configuration(proxyBeanMethods = false)
public class JacksonConfig {

	@Bean
	JsonMapperBuilderCustomizer rejectScalarToTextCoercion() {
		return builder -> builder.withCoercionConfig(LogicalType.Textual, config -> config
				.setCoercion(CoercionInputShape.Integer, CoercionAction.Fail)
				.setCoercion(CoercionInputShape.Float, CoercionAction.Fail)
				.setCoercion(CoercionInputShape.Boolean, CoercionAction.Fail));
	}

}
